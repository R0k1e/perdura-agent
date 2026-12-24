"""One declaration document per package digest: shipped, or admitted once."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from functools import cache
from pathlib import Path

import perdura.abi
import perdura.app.plugin_host
from perdura.abi.plugin.declaration_document import (
    PLUGIN_DECLARATION_FORMAT_REVISION,
    PluginDeclarationDocument,
    decode_plugin_declaration_document,
)
from perdura.abi.plugin.manifest import PluginManifest
from perdura.app.plugin_host.validation.model import (
    PluginValidationResult,
    RuleSeverity,
)
from perdura.infra.plugin.package_archive import PluginDeclarationValidator
from perdura.infra.plugin.validation_rules import check_python_dependencies
from perdura.infra.plugin.validation_sandbox import run_sandbox_checks
from perdura.infra.runtime.instance_cache import CacheArea, InstanceCache
from perdura.primitive.durable_io import make_directories
from perdura.primitive.identities import PluginContentDigest

PLUGIN_DECLARATIONS_AREA = "plugin-declarations"
_DOCUMENT_NAME = "declarations.json"


def shipped_declaration_documents_root() -> Path:
    """Digest-keyed Builtin declaration documents shipped with the installed code."""

    return Path(__file__).resolve().parents[2] / "plugins" / "builtin_declarations"


def _generator_source_roots() -> tuple[Path, ...]:
    """The code a declaration document is generated from, beyond the package.

    The Builtin package digest covers the Plugin's own sources and its shared
    Plugin closure. The Agent-visible text and signatures also come from the
    ABI package, this generator and the Plugin Host validation rules.
    """

    return (
        *(Path(entry).resolve() for entry in perdura.abi.__path__),
        Path(__file__).resolve().parent,
        *(Path(entry).resolve() for entry in perdura.app.plugin_host.__path__),
    )


def declaration_source_digest(roots: Iterable[Path] | None = None) -> str:
    """Digest every Python source a declaration document is generated from.

    The result is deterministic: files are visited in sorted relative order and
    both their path and bytes are hashed. The default roots are hashed once per
    process, since the loaded code does not change under a running process.
    """

    if roots is None:
        return _installed_declaration_source_digest()
    return _hash_sources(tuple(roots))


@cache
def _installed_declaration_source_digest() -> str:
    return _hash_sources(_generator_source_roots())


def _hash_sources(roots: tuple[Path, ...]) -> str:
    digest = hashlib.sha256()
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            digest.update(path.relative_to(root).as_posix().encode("utf-8"))
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
        digest.update(b"\1")
    return digest.hexdigest()


def declaration_key(
    digest: PluginContentDigest,
    source_digest: str | None = None,
    *,
    format_revision: int = PLUGIN_DECLARATION_FORMAT_REVISION,
    without_dependencies: bool = False,
) -> str:
    """The directory name of one document.

    It names the package digest, the generator sources and the document format
    revision, so a document written under another revision is never found. A
    Plugin may read signatures from an optional package it declares. A document
    written while a declared package was missing has a name of its own, so it
    serves only until the package is there.
    """

    sources = (
        _installed_declaration_source_digest()
        if source_digest is None
        else source_digest
    )
    named = f"{digest}:{sources}:{format_revision}"
    if without_dependencies:
        named += ":without-dependencies"
    return hashlib.sha256(named.encode()).hexdigest()


class _RejectedDeclaration(Exception):
    def __init__(self, result: PluginValidationResult) -> None:
        self.result = result
        super().__init__("Plugin admission did not produce valid declarations")


class PluginDeclarationStore:
    """Read a package's shipped document, or admit it into the Instance cache.

    The cache area owns the build of one key, so threads of one Host admit a
    package once and a rejected or interrupted admission publishes nothing.
    Admission is a pure function of the key, so two processes that both miss
    it publish the same document and either may win.
    """

    def __init__(
        self,
        cache: InstanceCache,
        *,
        validator: PluginDeclarationValidator = run_sandbox_checks,
        shipped_root: Path | None = None,
    ) -> None:
        self._area: CacheArea = cache.area(PLUGIN_DECLARATIONS_AREA)
        self._validator = validator
        self._shipped_root = shipped_root
        # By document name, so a package installed meanwhile is seen.
        self._results: dict[str, PluginValidationResult] = {}
        self._admitted: set[PluginContentDigest] = set()

    @property
    def root(self) -> Path:
        return self._area.root

    def admitted_beside_shipped(self, digests: Iterable[PluginContentDigest]) -> int:
        """How many of `digests` this store admitted although documents shipped."""

        admitted = sum(1 for digest in digests if digest in self._admitted)
        return admitted if _has_shipped_documents(self._shipped_root) else 0

    def shipped_declarations(
        self, manifest: PluginManifest, digest: PluginContentDigest
    ) -> PluginDeclarationDocument:
        """The document shipped for `digest`; no other source and no admission.

        A core plugin's declarations are part of the installed code, so a
        missing document means the code was not built.
        """

        shipped = self._shipped(self._key(manifest, digest), digest)
        if shipped is None or shipped.declarations is None:
            raise ValueError(
                "A core plugin's shipped declaration document is missing; "
                f"digest={digest} root={self._shipped_root}; regenerate it with "
                "the checkout's prepare step or reinstall"
            )
        return shipped.declarations

    def validate_declarations(
        self,
        plugin_dir: Path,
        manifest: PluginManifest,
        *,
        content_digest: PluginContentDigest,
    ) -> PluginValidationResult:
        key = self._key(manifest, content_digest)
        shipped = self._shipped(key, content_digest)
        if shipped is not None:
            return shipped

        def build(staging: Path) -> None:
            admitted = self._validator(
                plugin_dir, manifest, content_digest=content_digest
            )
            document = admitted.declarations
            if document is not None and document.content_digest != content_digest:
                raise ValueError("Admission produced a declaration for another digest")
            if document is None or any(
                item.severity is RuleSeverity.ERROR for item in admitted.violations
            ):
                raise _RejectedDeclaration(admitted)
            make_directories(staging)
            (staging / _DOCUMENT_NAME).write_text(
                document.model_dump_json(), encoding="utf-8"
            )
            self._results[key] = admitted
            self._admitted.add(content_digest)

        def verify(entry: Path) -> bool:
            return _read_document(entry, content_digest) is not None

        try:
            entry = self._area.hold_for_lifetime(key, build=build, verify=verify)
        except _RejectedDeclaration as rejected:
            return rejected.result
        if key not in self._results:
            self._results[key] = PluginValidationResult(
                declarations=_read_document(entry, content_digest)
            )
        return self._results[key]

    def _key(self, manifest: PluginManifest, digest: PluginContentDigest) -> str:
        """The document to use: a complete one, else one for what is installed."""

        complete = declaration_key(digest)
        if (
            self._shipped(complete, digest) is not None
            or _read_document(self.root / complete, digest) is not None
            or not check_python_dependencies(manifest)
        ):
            return complete
        return declaration_key(digest, without_dependencies=True)

    def _shipped(
        self, key: str, digest: PluginContentDigest
    ) -> PluginValidationResult | None:
        """The shipped or already read document named `key`, decoded once."""

        completed = self._results.get(key)
        if completed is None and self._shipped_root is not None:
            document = _read_document(self._shipped_root / key, digest)
            if document is not None:
                completed = PluginValidationResult(declarations=document)
                self._results[key] = completed
        return completed


def _has_shipped_documents(shipped_root: Path | None) -> bool:
    if shipped_root is None:
        return False
    try:
        return any(child.is_dir() for child in shipped_root.iterdir())
    except OSError:
        return False


def _read_document(
    entry: Path, digest: PluginContentDigest
) -> PluginDeclarationDocument | None:
    """The document in `entry`, or None unless it decodes and names `digest`."""

    try:
        document = decode_plugin_declaration_document(
            (entry / _DOCUMENT_NAME).read_bytes()
        )
    except (OSError, ValueError):
        return None
    return document if document.content_digest == digest else None


def retained_declaration_keys(cache_root: Path) -> frozenset[str]:
    """Retain immutable admission artifacts across ordinary Host lifetimes."""

    area = cache_root / PLUGIN_DECLARATIONS_AREA
    if not area.is_dir():
        return frozenset()
    return frozenset(
        entry.name
        for entry in area.iterdir()
        if entry.is_dir()
        and len(entry.name) == 64
        and all(character in "0123456789abcdef" for character in entry.name)
    )
