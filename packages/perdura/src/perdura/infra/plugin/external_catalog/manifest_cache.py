"""Instance-cached marketplace manifest bodies and their HTTP validators.

One record per configured manifest URL lives in a directory the Host holds
in the Instance cache, so the first search after a restart sends the stored
`ETag`/`Last-Modified` and a `304` answer reuses the stored body. A record is
a cache entry, never state: a missing, unreadable or digest-mismatched record
is a miss and the next fetch is unconditional. Each record is replaced by one
atomic rename, so a concurrent reader sees the old record or the new one.

The directory is bounded by construction: only configured manifest URLs have
records, every write removes records for any other URL, and a body larger
than the manifest fetch limit is never stored or read.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path

from perdura.infra.runtime.instance_cache import CacheArea
from perdura.primitive.durable_io import make_directories
from pydantic import BaseModel, ConfigDict, ValidationError

EXTERNAL_CATALOG_AREA = "external-catalog"
# Host, settings, provider and runtime-check cache opens retain this entry,
# so those administration paths preserve conditional-fetch evidence.
MANIFEST_CACHE_KEY = "manifests"
_RECORD_SUFFIX = ".json"
_TEMPORARY_PREFIX = ".tmp-"
# A record is its body as JSON text plus a few short fields; escaping can at
# most double the body.
_RECORD_OVERHEAD_BYTES = 64 * 1024


class CachedManifest(BaseModel):
    """One stored manifest body, its validators and its digest."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    url: str
    etag: str | None
    last_modified: str | None
    body_digest: str
    body: str

    def content(self) -> bytes:
        return self.body.encode("utf-8")


class MarketplaceManifestCache:
    """Read and replace manifest records in one Host-held cache directory."""

    def __init__(
        self,
        directory: Path,
        *,
        configured_urls: frozenset[str],
        body_limit: int,
        storage_guard: Callable[[], None],
    ) -> None:
        self._directory = directory
        self._configured_keys = {_key(url): url for url in configured_urls}
        self._body_limit = body_limit
        self._storage_guard = storage_guard

    def load(self, url: str) -> CachedManifest | None:
        record_path = self._record_path(url)
        try:
            if record_path.stat().st_size > self._record_limit():
                return None
            record = CachedManifest.model_validate_json(record_path.read_bytes())
        except (OSError, ValidationError):
            return None
        content = record.content()
        if (
            record.url != url
            or len(content) > self._body_limit
            or sha256(content).hexdigest() != record.body_digest
        ):
            return None
        return record

    def store(
        self,
        url: str,
        *,
        etag: str | None,
        last_modified: str | None,
        content: bytes,
    ) -> CachedManifest:
        """Replace the record for `url`; the body must be UTF-8 text."""

        if url not in self._configured_keys.values():
            raise ValueError(f"manifest cache stores only configured URLs; url={url!r}")
        if len(content) > self._body_limit:
            raise ValueError(f"manifest exceeds the cache body limit; url={url!r}")
        record = CachedManifest(
            url=url,
            etag=etag,
            last_modified=last_modified,
            body_digest=sha256(content).hexdigest(),
            body=content.decode("utf-8"),
        )
        self._storage_guard()
        make_directories(self._directory)
        self._remove_unconfigured()
        payload = record.model_dump_json().encode("utf-8")
        temporary_name = f"{_TEMPORARY_PREFIX}{uuid.uuid4().hex}"
        destination_name = f"{_key(url)}{_RECORD_SUFFIX}"
        # The directory is the Host-held cache entry. Replacement uses that
        # directory's own descriptor, never an Agent file publication.
        directory = os.open(
            self._directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
        )
        try:
            descriptor = os.open(
                temporary_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC,
                0o600,
                dir_fd=directory,
            )
            try:
                with os.fdopen(os.dup(descriptor), "wb") as output:
                    output.write(payload)
                    output.flush()
                    os.fsync(output.fileno())
                self._storage_guard()
                os.replace(
                    temporary_name,
                    destination_name,
                    src_dir_fd=directory,
                    dst_dir_fd=directory,
                )
            except BaseException:
                # Remove only the exclusively created inode, never an unrelated raced name.
                held = os.fstat(descriptor)
                try:
                    current = os.stat(
                        temporary_name, dir_fd=directory, follow_symlinks=False
                    )
                except FileNotFoundError:
                    current = None
                if current is not None and (held.st_dev, held.st_ino) == (
                    current.st_dev,
                    current.st_ino,
                ):
                    os.unlink(temporary_name, dir_fd=directory)
                raise
            finally:
                os.close(descriptor)
        finally:
            os.close(directory)
        return record

    def _remove_unconfigured(self) -> None:
        for child in self._directory.iterdir():
            name = child.name
            if name.startswith(_TEMPORARY_PREFIX):
                continue
            if (
                name.endswith(_RECORD_SUFFIX)
                and name.removesuffix(_RECORD_SUFFIX) in self._configured_keys
            ):
                continue
            if child.is_file() or child.is_symlink():
                child.unlink(missing_ok=True)

    def _record_path(self, url: str) -> Path:
        return self._directory / f"{_key(url)}{_RECORD_SUFFIX}"

    def _record_limit(self) -> int:
        return 2 * self._body_limit + _RECORD_OVERHEAD_BYTES


def hold_manifest_cache(
    area: CacheArea,
    *,
    configured_urls: frozenset[str],
    body_limit: int,
    storage_guard: Callable[[], None],
) -> MarketplaceManifestCache:
    """Hold the manifest entry for the cache's lifetime and return its reader."""

    directory = area.hold_for_lifetime(
        MANIFEST_CACHE_KEY, build=_empty_directory, verify=Path.is_dir
    )
    return MarketplaceManifestCache(
        directory,
        configured_urls=configured_urls,
        body_limit=body_limit,
        storage_guard=storage_guard,
    )


def _empty_directory(target: Path) -> None:
    target.mkdir()


def _key(url: str) -> str:
    return sha256(url.encode("utf-8")).hexdigest()[:32]


__all__ = [
    "EXTERNAL_CATALOG_AREA",
    "MANIFEST_CACHE_KEY",
    "CachedManifest",
    "MarketplaceManifestCache",
    "hold_manifest_cache",
]
