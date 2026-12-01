"""Admitted declaration documents shared by every Instance of one user.

A declaration document is a pure function of its key: the package digest and
the digest of the generator sources. Admitting it costs a validation child, so
the first Instance that admits a key publishes the document here and every
later Instance of the same user takes it from this directory instead.

The cache lives outside every Instance, under the user's data directory. It is
not under `~/.cache` or `~/Library/Caches`, which a macOS Task may write; a
document names the package-local code the Host later calls, so only the Host
user's own processes outside a Task may write it.

Layout: ``<root>/<key>/declarations.json`` is immutable. An entry becomes
visible only by one atomic directory rename, so a reader never sees a partial
document and the first publisher of a key wins. ``<root>/admission-<key>.lock``
orders the Hosts of one machine: the first to miss a key admits it while the
others wait and then read its document. Every reader verifies what it reads;
a document that does not decode or names another digest is never used and is
replaced by the next admission. The cache keeps a bounded number of keys, the
most recently published, so a development checkout that changes sources does
not grow it without end.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import portalocker
from perdura.abi.plugin.declaration_document import decode_plugin_declaration_document
from perdura.primitive.durable_io import make_directories, sync_directory, sync_file
from perdura.primitive.identities import PluginContentDigest

USER_DECLARATION_CACHE_ENTRIES = 400
_DOCUMENT_NAME = "declarations.json"
_KEY = re.compile(r"[0-9a-f]{64}")
_STAGING_PREFIX = "staging-"
_ADMISSION_PREFIX = "admission-"
_LOCK_TIMEOUT_SECONDS = 180.0


def user_declaration_cache_root(home: Path | None = None) -> Path | None:
    """The user's declaration cache directory, or None without a home."""

    if home is None:
        try:
            home = Path.home()
        except RuntimeError:
            return None
    return home / ".local" / "share" / "perdura" / "plugin-declarations"


class UserDeclarationCache:
    """One user's immutable, verified, bounded declaration documents."""

    def __init__(
        self, root: Path, *, retained_entries: int = USER_DECLARATION_CACHE_ENTRIES
    ) -> None:
        self._root = root
        self._retained = retained_entries

    @property
    def root(self) -> Path:
        return self._root

    def read(self, key: str, digest: PluginContentDigest) -> bytes | None:
        """The verified document bytes for `key`, or None when absent or unusable."""

        try:
            raw = (self._root / key / _DOCUMENT_NAME).read_bytes()
            document = decode_plugin_declaration_document(raw)
        except (OSError, ValueError):
            return None
        return raw if document.content_digest == digest else None

    @contextmanager
    def admitting(self, key: str) -> Iterator[bool]:
        """Order the Hosts of this machine that admit `key`; yields availability.

        The first holder admits and publishes while the others wait, then read
        what it published. Yields False when the directory cannot be used, so
        the caller admits without sharing. Holding the lock also makes every
        staging directory of `key` an abandoned one, which is removed here.
        """

        try:
            make_directories(self._root, mode=0o700)
            lock = portalocker.Lock(
                self._root / f"{_ADMISSION_PREFIX}{key}.lock",
                mode="a+b",
                timeout=_LOCK_TIMEOUT_SECONDS,
            )
            lock.acquire()
        except (OSError, portalocker.exceptions.LockException):
            yield False
            return
        try:
            for stale in self._root.glob(f"{_STAGING_PREFIX}{key}-*"):
                shutil.rmtree(stale, ignore_errors=True)
            yield True
        finally:
            lock.release()

    def publish(self, key: str, digest: PluginContentDigest, encoded: bytes) -> None:
        """Publish `encoded` under `key` while holding its admission lock.

        A failure to write leaves the cache as it was: sharing is an
        optimization and never fails an admission.
        """

        entry = self._root / key
        staging = self._root / f"{_STAGING_PREFIX}{key}-{uuid.uuid4().hex}"
        try:
            staging.mkdir(mode=0o755)
            document = staging / _DOCUMENT_NAME
            with document.open("wb") as stream:
                stream.write(encoded)
                sync_file(stream)
            document.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
            sync_directory(staging)
            if entry.exists() and self.read(key, digest) is None:
                # An entry that fails verification is replaced, never trusted.
                shutil.rmtree(entry, ignore_errors=True)
            try:
                os.rename(staging, entry)
            except OSError:
                # Another publisher's verified entry won; keep it.
                if self.read(key, digest) is None:
                    return
            sync_directory(self._root)
        except OSError:
            return
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        self._prune()

    def _prune(self) -> None:
        try:
            entries = sorted(
                (
                    child
                    for child in self._root.iterdir()
                    if _KEY.fullmatch(child.name) and child.is_dir()
                ),
                key=lambda child: child.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            return
        for stale in entries[self._retained :]:
            shutil.rmtree(stale, ignore_errors=True)
            (self._root / f"{_ADMISSION_PREFIX}{stale.name}.lock").unlink(
                missing_ok=True
            )
