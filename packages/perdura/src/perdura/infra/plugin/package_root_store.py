"""Plugin package roots as entries of the Instance cache.

A package root that code is imported or served from is the entry of its
content digest in the cache area ``plugin-packages``: exactly the canonical
members of that digest, as read-only files. Holding, publication, repair and
reclamation are the Instance cache's one rule.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

from perdura.abi.plugin.declaration_document import PluginDeclarationDocument
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.app.plugin_host.validation.model import (
    PluginAppProfileRefused,
    RuleSeverity,
    ValidationTarget,
)
from perdura.infra.plugin.declaration_store import (
    PluginDeclarationStore,
    shipped_declaration_documents_root,
)
from perdura.infra.plugin.package_archive import (
    CanonicalPluginPackage,
    app_profile_declarations,
    materialize_plugin_package_contents,
    read_plugin_package_contents,
)
from perdura.infra.runtime.instance_cache import (
    CacheArea,
    EntryBuilder,
    EntryVerifier,
    InstanceCache,
)
from perdura.kernel.core_plugins import CORE_PLUGINS
from perdura.primitive.identities import PluginContentDigest, PluginName, PluginVersion

PLUGIN_PACKAGES_AREA = "plugin-packages"
_WRITE_BITS = stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH


class PluginPackageRootStore:
    """Hold verified package roots, one cache entry per content digest."""

    def __init__(
        self,
        cache: InstanceCache,
        *,
        declarations: PluginDeclarationStore | None = None,
    ) -> None:
        self._area: CacheArea = cache.area(PLUGIN_PACKAGES_AREA)
        self.declarations = (
            PluginDeclarationStore(
                cache, shared_root=shipped_declaration_documents_root()
            )
            if declarations is None
            else declarations
        )

    @classmethod
    def for_user(cls, cache: InstanceCache) -> PluginPackageRootStore:
        """The production store: its declarations also come from the user's cache."""

        return cls(cache, declarations=PluginDeclarationStore.for_user(cache))

    def declaration_document(
        self,
        package: CanonicalPluginPackage,
        *,
        available_plugins: frozenset[tuple[PluginName, PluginVersion]] = frozenset(),
        trusted_builtin: bool = False,
        workspace_authored: bool = False,
    ) -> tuple[PluginDeclarationDocument, PluginModulePackage]:
        """Read or admit declarations while holding their source for this call.

        A core Builtin's document is the shipped one and is never admitted.
        """

        contents = read_plugin_package_contents(
            package.content, expected_digest=package.content_digest
        )
        if contents.canonical_manifest() != package.manifest:
            raise ValueError("Plugin package manifest differs from its bytes")
        app = (
            None
            if trusted_builtin
            else app_profile_declarations(
                contents, workspace_authored=workspace_authored
            )
        )
        with self.hold(package) as root:
            module_package = self.module_package(
                name=package.manifest.name,
                content_digest=package.content_digest,
                root=root,
            )
            if app is not None:
                return app, module_package
            if trusted_builtin and package.manifest.name in CORE_PLUGINS:
                return (
                    self.declarations.shipped_declarations(package.content_digest),
                    module_package,
                )
            result = self.declarations.validate_declarations(
                ValidationTarget(plugin_dir=root, available_plugins=available_plugins),
                content_digest=package.content_digest,
            )
            if result.declarations is None or any(
                item.severity is RuleSeverity.ERROR for item in result.violations
            ):
                raise ValueError(
                    "Plugin declaration admission failed; "
                    f"name={package.manifest.name!r} "
                    f"problems={tuple(item.remediation.problem for item in result.violations)!r}"
                )
            if not trusted_builtin and result.declarations.ui:
                raise PluginAppProfileRefused(
                    "App UI must come from the verified manifest."
                )
            return result.declarations, module_package

    def module_package(
        self, *, name: PluginName, content_digest: PluginContentDigest, root: Path
    ) -> PluginModulePackage:
        """Bind executable source to the existing entry's process lease."""

        if root.resolve() != self._area.entry(str(content_digest)).resolve():
            raise ValueError("Plugin executable source must use its digest cache entry")
        return PluginModulePackage(
            name=name,
            content_digest=content_digest,
            root=root,
            lease_lock=self._area.lock_path(str(content_digest)),
        )

    @property
    def root(self) -> Path:
        return self._area.root

    @contextmanager
    def hold(self, package: CanonicalPluginPackage) -> Iterator[Path]:
        """Yield the verified root of `package`, held shared for the block."""

        build, verify = _entry_rules(package)
        with self._area.hold(
            str(package.content_digest), build=build, verify=verify
        ) as entry:
            yield entry

    def hold_for_lifetime(self, package: CanonicalPluginPackage) -> Path:
        """Return the verified root of `package`, held until the cache closes."""

        build, verify = _entry_rules(package)
        return self._area.hold_for_lifetime(
            str(package.content_digest), build=build, verify=verify
        )

    def reclaim(self) -> None:
        """Remove every package root no live holder holds.

        This is the reclaim pass every cache open runs, run again when a
        closing Context released its holds; an entry a live holder still
        holds cannot be locked exclusively and stays.
        """

        self._area.reclaim()


def _entry_rules(
    package: CanonicalPluginPackage,
) -> tuple[EntryBuilder, EntryVerifier]:
    contents = read_plugin_package_contents(
        package.content, expected_digest=package.content_digest
    )
    expected = dict(contents.entries)

    def build(staging: Path) -> None:
        materialize_plugin_package_contents(contents, target_root=staging)
        _make_read_only(staging)

    def verify(entry: Path) -> bool:
        return _holds_exactly(entry, expected)

    return build, verify


def _make_read_only(root: Path) -> None:
    """Make every member file read-only, leaving directories removable.

    A directory keeps owner write so that removing the Instance, or the whole
    cache root, needs no permission repair; no process writes into an entry,
    and verification refuses any file the digest does not name.
    """

    for directory, _, files in os.walk(root):
        for name in files:
            path = Path(directory, name)
            path.chmod(stat.S_IMODE(path.stat().st_mode) & ~_WRITE_BITS)


def _holds_exactly(entry: Path, expected: Mapping[str, bytes]) -> bool:
    """Whether `entry` holds the `expected` files, byte for byte, and no other."""

    if entry.is_symlink() or not entry.is_dir():
        return False
    found = 0
    for path in entry.rglob("*"):
        if path.is_symlink():
            return False
        if path.is_dir():
            continue
        if not path.is_file():
            return False
        content = expected.get(path.relative_to(entry).as_posix())
        if content is None or path.read_bytes() != content:
            return False
        found += 1
    return found == len(expected)


__all__ = ["PLUGIN_PACKAGES_AREA", "PluginPackageRootStore"]
