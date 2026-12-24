"""Persist completed admission declarations once for each package digest."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from concurrent.futures import Future
from dataclasses import dataclass
from enum import StrEnum
from functools import cache
from pathlib import Path
from threading import Lock

import perdura.abi
import perdura.app.plugin_host
import portalocker
from perdura.abi.plugin.declaration_document import (
    PLUGIN_DECLARATION_FORMAT_REVISION,
    PluginDeclarationDocument,
    decode_plugin_declaration_document,
)
from perdura.app.plugin_host.validation.model import (
    PluginValidationResult,
    RuleSeverity,
    ValidationTarget,
)
from perdura.infra.plugin.package_archive import PluginDeclarationValidator
from perdura.infra.plugin.user_declaration_cache import (
    UserDeclarationCache,
    user_declaration_cache_root,
)
from perdura.infra.plugin.validation_rules import (
    check_python_dependencies,
    parse_manifest,
)
from perdura.infra.plugin.validator import validate_plugin_declaration_shape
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


class DeclarationSource(StrEnum):
    """Where one digest's document came from when this store obtained it."""

    CACHED = "cached"
    SHIPPED = "shipped"
    SHARED = "shared"
    ADMITTED = "admitted"


@dataclass(frozen=True, slots=True)
class DeclarationReport:
    """Where a set of digests obtained their documents, and what shipped."""

    shipped_documents_present: bool
    sources: Mapping[PluginContentDigest, DeclarationSource]

    def count(self, source: DeclarationSource) -> int:
        return sum(1 for found in self.sources.values() if found is source)

    @property
    def shipped_stale(self) -> bool:
        """Shipped documents exist, yet some digest did not use one."""

        return self.shipped_documents_present and any(
            found in (DeclarationSource.SHARED, DeclarationSource.ADMITTED)
            for found in self.sources.values()
        )


class _RejectedDeclaration(Exception):
    def __init__(self, result: PluginValidationResult) -> None:
        self.result = result
        super().__init__("Plugin admission did not produce valid declarations")


class _DeclarationProducer:
    """Process owner of root-independent, immutable admission documents."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._attempts: dict[str, Future[PluginValidationResult]] = {}

    def produce(
        self,
        validator: PluginDeclarationValidator,
        target: ValidationTarget,
        digest: PluginContentDigest,
        key: str,
    ) -> PluginValidationResult:
        """Admit the document `key` names once in this process."""
        with self._lock:
            attempt = self._attempts.get(key)
            producer = attempt is None
            if attempt is None:
                attempt = Future()
                self._attempts[key] = attempt
        if not producer:
            return attempt.result()
        try:
            result = validator(target, content_digest=digest)
            if (
                result.declarations is not None
                and result.declarations.content_digest != digest
            ):
                raise ValueError("Admission produced a declaration for another digest")
        except BaseException as error:
            attempt.set_exception(error)
            with self._lock:
                self._attempts.pop(key)
            raise
        attempt.set_result(result)
        if result.declarations is None or any(
            item.severity is RuleSeverity.ERROR for item in result.violations
        ):
            with self._lock:
                self._attempts.pop(key)
        return result


_DECLARATION_PRODUCER = _DeclarationProducer()


class PluginDeclarationStore:
    """An Instance owns immutable declaration artifacts and admission attempts.

    The in-flight owner joins threads, while the cache-area build lock joins
    processes. A rejected or interrupted validation publishes no artifact and
    can be retried. Warm readers share the already decoded immutable document.
    A digest-keyed shipped document is a production source for the same store,
    and the user-level cache is the next one: a document any Instance of this
    user admitted under the same key is reused without a validation child.
    """

    def __init__(
        self,
        cache: InstanceCache,
        *,
        validator: PluginDeclarationValidator = validate_plugin_declaration_shape,
        shared_root: Path | None = None,
        user_cache_root: Path | None = None,
        source_digest: str | None = None,
    ) -> None:
        self._area: CacheArea = cache.area(PLUGIN_DECLARATIONS_AREA)
        self._validator = validator
        self._shared_root = shared_root
        self._user = (
            None if user_cache_root is None else UserDeclarationCache(user_cache_root)
        )
        self._sources: dict[PluginContentDigest, DeclarationSource] = {}
        self._source_digest = source_digest
        self._lock = Lock()
        self._results: dict[PluginContentDigest, PluginValidationResult] = {}
        self._attempts: dict[PluginContentDigest, Future[PluginValidationResult]] = {}

    @property
    def root(self) -> Path:
        return self._area.root

    @classmethod
    def for_user(cls, cache: InstanceCache) -> PluginDeclarationStore:
        """The production store: shipped documents, then the user's shared cache."""

        return cls(
            cache,
            shared_root=shipped_declaration_documents_root(),
            user_cache_root=user_declaration_cache_root(),
        )

    def report(self, digests: Iterable[PluginContentDigest]) -> DeclarationReport:
        """Where each of `digests` obtained its document in this store."""

        with self._lock:
            sources = {
                digest: self._sources[digest]
                for digest in digests
                if digest in self._sources
            }
        return DeclarationReport(
            shipped_documents_present=_has_shipped_documents(self._shared_root),
            sources=sources,
        )

    def shipped_declarations(
        self, digest: PluginContentDigest
    ) -> PluginDeclarationDocument:
        """The document shipped for `digest`; no other source and no admission.

        A core plugin's declarations are part of the installed code, so a
        missing document means the code was not built.
        """

        with self._lock:
            completed = self._results.get(digest)
        if completed is not None and completed.declarations is not None:
            return completed.declarations
        encoded = _read_shipped_document(
            self._shared_root, digest, declaration_key(digest, self._source_digest)
        )
        if encoded is None:
            raise ValueError(
                "A core plugin's shipped declaration document is missing; "
                f"digest={digest} root={self._shared_root}; regenerate it with "
                "the checkout's prepare step or reinstall"
            )
        document = decode_plugin_declaration_document(encoded)
        with self._lock:
            self._results[digest] = PluginValidationResult(declarations=document)
            self._sources[digest] = DeclarationSource.SHIPPED
        return document

    def validate_declarations(
        self,
        target: ValidationTarget,
        *,
        content_digest: PluginContentDigest,
    ) -> PluginValidationResult:
        with self._lock:
            completed = self._results.get(content_digest)
            if completed is not None:
                return completed
            attempt = self._attempts.get(content_digest)
            producer = attempt is None
            if attempt is None:
                attempt = Future()
                self._attempts[content_digest] = attempt
        if not producer:
            return attempt.result()
        try:
            result = self._validate_persisted(target, content_digest)
        except BaseException as error:
            attempt.set_exception(error)
            with self._lock:
                self._attempts.pop(content_digest)
            raise
        with self._lock:
            if result.declarations is not None:
                self._results[content_digest] = result
            attempt.set_result(result)
            self._attempts.pop(content_digest)
        return result

    def _validate_persisted(
        self, target: ValidationTarget, digest: PluginContentDigest
    ) -> PluginValidationResult:
        produced: PluginValidationResult | None = None
        source = DeclarationSource.CACHED
        key = self._key(target, digest)

        def build(staging: Path) -> None:
            nonlocal produced, source
            encoded = _read_shipped_document(self._shared_root, digest, key)
            if encoded is not None:
                source = DeclarationSource.SHIPPED
                produced = PluginValidationResult(
                    declarations=decode_plugin_declaration_document(encoded)
                )
            else:
                encoded, produced, source = self._shared_or_admitted(
                    target, digest, key
                )
            make_directories(staging.parent)
            staging.mkdir()
            (staging / _DOCUMENT_NAME).write_bytes(encoded)

        def verify(entry: Path) -> bool:
            try:
                document = decode_plugin_declaration_document(
                    (entry / _DOCUMENT_NAME).read_bytes()
                )
            except (OSError, ValueError):
                return False
            return document.content_digest == digest

        # This is a cache entry lock too: the ordinary cache reclaimer cannot
        # unlink a build identity while its validation owns the lock.
        lock_path = self.root / f"admission-{key}.lock"
        self._area.require_available()
        make_directories(self.root)
        with portalocker.Lock(lock_path, mode="a+b", timeout=180):
            try:
                entry = self._area.hold_for_lifetime(key, build=build, verify=verify)
            except _RejectedDeclaration as rejected:
                return rejected.result
            with self._lock:
                self._sources[digest] = source
            if produced is not None:
                return produced
            return PluginValidationResult(
                declarations=decode_plugin_declaration_document(
                    (entry / _DOCUMENT_NAME).read_bytes()
                )
            )

    def _key(self, target: ValidationTarget, digest: PluginContentDigest) -> str:
        """The document to use: a complete one, else one for what is installed."""

        complete = declaration_key(digest, self._source_digest)
        manifest, _ = parse_manifest(target)
        if (
            manifest is None
            or not check_python_dependencies(manifest)
            or (self.root / complete).is_dir()
            or _read_shipped_document(self._shared_root, digest, complete) is not None
            or (
                self._user is not None and self._user.read(complete, digest) is not None
            )
        ):
            return complete
        return declaration_key(digest, self._source_digest, without_dependencies=True)

    def _shared_or_admitted(
        self, target: ValidationTarget, digest: PluginContentDigest, key: str
    ) -> tuple[bytes, PluginValidationResult, DeclarationSource]:
        """Take the user's shared document, or admit and share a new one."""

        user = self._user
        if user is None:
            encoded, produced = self._admit(target, digest, key)
            return encoded, produced, DeclarationSource.ADMITTED
        found = user.read(key, digest)
        if found is not None:
            return found, _decoded(found), DeclarationSource.SHARED
        with user.admitting(key) as available:
            if available:
                found = user.read(key, digest)
                if found is not None:
                    return found, _decoded(found), DeclarationSource.SHARED
            encoded, produced = self._admit(target, digest, key)
            if available:
                user.publish(key, digest, encoded)
            return encoded, produced, DeclarationSource.ADMITTED

    def _admit(
        self, target: ValidationTarget, digest: PluginContentDigest, key: str
    ) -> tuple[bytes, PluginValidationResult]:
        produced = _DECLARATION_PRODUCER.produce(self._validator, target, digest, key)
        document = produced.declarations
        if document is None or any(
            item.severity is RuleSeverity.ERROR for item in produced.violations
        ):
            raise _RejectedDeclaration(produced)
        return document.model_dump_json().encode("utf-8"), produced


def _decoded(encoded: bytes) -> PluginValidationResult:
    return PluginValidationResult(
        declarations=decode_plugin_declaration_document(encoded)
    )


def _has_shipped_documents(shared_root: Path | None) -> bool:
    if shared_root is None:
        return False
    try:
        return any(child.is_dir() for child in shared_root.iterdir())
    except OSError:
        return False


def _read_shipped_document(
    shared_root: Path | None, digest: PluginContentDigest, key: str
) -> bytes | None:
    if shared_root is None:
        return None
    path = shared_root / key / _DOCUMENT_NAME
    try:
        raw = path.read_bytes()
        document = decode_plugin_declaration_document(raw)
    except (OSError, ValueError):
        return None
    if document.content_digest != digest:
        return None
    return raw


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
