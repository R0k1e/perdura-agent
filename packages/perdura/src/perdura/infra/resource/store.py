"""Content-addressed immutable bytes store confined to one owning scope root."""

from __future__ import annotations

import hashlib
import re
from os import utime
from pathlib import Path

from perdura.abi.plugin.resource import ResourceDigest
from perdura.kernel.resource.errors import ResourceCorrupt
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    ResourceStoreLocator,
    canonical_resource_locator,
    validate_resource_locator,
)
from perdura.primitive.durable_io import (
    PublicationMode,
    ensure_directory,
    sync_published_file,
    write_bytes,
)
from pydantic import BaseModel, ConfigDict


class ContentWriteResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    digest: ResourceDigest
    size: ByteCount
    locator: ResourceStoreLocator
    created: bool


class ContentAddressedResourceStore:
    """Filesystem bytes authority; Resource identity remains Actor-owned."""

    def __init__(self, root: Path) -> None:
        self._declared_root = root.absolute()
        self._root = root.resolve()

    def reconcile_unpublished(
        self,
        records: tuple[ResourceRecord, ...],
        *,
        indexed_digests: frozenset[ResourceDigest] = frozenset(),
        put_before: float | None = None,
    ) -> None:
        """Discard interrupted preparation before this owner accepts writes.

        Bytes are committed when a Resource record or the Context value index
        names them; any other content file was put by a write whose fact never
        committed. `put_before` spares a file put since then, for a store whose
        writers may put bytes before its owner opens.
        """

        if any(
            path.is_symlink()
            for path in (self._declared_root, *self._declared_root.parents)
        ):
            return
        retained = frozenset(str(record.locator) for record in records) | frozenset(
            str(canonical_resource_locator(digest)) for digest in indexed_digests
        )
        content = self._root / "sha256"
        if content.is_symlink() or not content.is_dir():
            return
        for directory in content.iterdir():
            if (
                directory.is_symlink()
                or not directory.is_dir()
                or re.fullmatch(r"[0-9a-f]{2}", directory.name) is None
            ):
                continue
            for path in directory.iterdir():
                if path.is_symlink() or not path.is_file():
                    continue
                if put_before is not None and path.stat().st_mtime >= put_before:
                    continue
                temporary = re.fullmatch(
                    rf"\.({directory.name}[0-9a-f]{{62}})\.[a-z0-9_]{{8}}\.tmp",
                    path.name,
                )
                digest = re.fullmatch(r"[0-9a-f]{64}", path.name)
                unpublished = (
                    digest is not None
                    and path.name.startswith(directory.name)
                    and path.relative_to(self._root).as_posix() not in retained
                )
                if temporary is not None or unpublished:
                    path.unlink()

    def put(self, data: bytes) -> ContentWriteResult:
        digest = ResourceDigest(hashlib.sha256(data).hexdigest())
        locator = canonical_resource_locator(digest)
        target = self.resolve_content_path(locator)
        ensure_directory(target.parent)
        target = self.resolve_content_path(locator)
        if target.exists():
            self._verify_bytes(
                target.read_bytes(),
                digest=digest,
                size=ByteCount(len(data)),
                location=locator,
            )
            # Put again, so it is as young as the fact that is about to name it.
            utime(target)
            sync_published_file(target)
            return ContentWriteResult(
                digest=digest,
                size=ByteCount(len(data)),
                locator=locator,
                created=False,
            )
        try:
            write_bytes(target, data, permissions=0o600, mode=PublicationMode.EXCLUSIVE)
            created = True
        except FileExistsError:
            self._verify_bytes(
                target.read_bytes(),
                digest=digest,
                size=ByteCount(len(data)),
                location=locator,
            )
            sync_published_file(target)
            created = False
        return ContentWriteResult(
            digest=digest,
            size=ByteCount(len(data)),
            locator=locator,
            created=created,
        )

    def read(self, record: ResourceRecord) -> bytes:
        target = self.resolve_content_path(record.locator)
        if not target.is_file():
            raise ResourceCorrupt(
                "Registered Resource content is missing; "
                f"resource_id={record.resource_id!r} locator={record.locator!r}"
            )
        data = target.read_bytes()
        self._verify_bytes(
            data,
            digest=record.digest,
            size=record.size,
            location=record.locator,
        )
        return data

    def verify(self, record: ResourceRecord) -> bool:
        self.read(record)
        return True

    def read_history_body(self, digest: ResourceDigest, size: ByteCount) -> bytes:
        locator = canonical_resource_locator(digest)
        target = self.resolve_content_path(locator)
        try:
            with target.open("rb") as body:
                data = body.read(size + 1)
        except OSError as error:
            raise ResourceCorrupt(
                f"Cannot read historical Resource content; locator={locator!r}"
            ) from error
        self._verify_bytes(data, digest=digest, size=size, location=locator)
        return data

    def read_content(self, digest: ResourceDigest) -> bytes | None:
        """The verified bytes of one digest, or None when the store lacks them."""

        locator = canonical_resource_locator(digest)
        target = self.resolve_content_path(locator)
        try:
            data = target.read_bytes()
        except FileNotFoundError:
            return None
        except OSError as error:
            raise ResourceCorrupt(
                f"Cannot read stored content; locator={locator!r}"
            ) from error
        self._verify_bytes(
            data, digest=digest, size=ByteCount(len(data)), location=locator
        )
        return data

    def remove(self, digest: ResourceDigest) -> bool:
        """Delete one digest's bytes; False when the store did not hold them."""

        target = self.resolve_content_path(canonical_resource_locator(digest))
        try:
            target.unlink()
        except FileNotFoundError:
            return False
        return True

    def resolve_content_path(self, locator: ResourceStoreLocator) -> Path:
        validate_resource_locator(locator)
        candidate = (self._root / Path(str(locator))).resolve()
        if not candidate.is_relative_to(self._root):
            raise PermissionError(
                "ContentAddressedResourceStore path must remain confined; "
                f"root={self._root!s} locator={locator!r}"
            )
        return candidate

    def _verify_bytes(
        self,
        data: bytes,
        *,
        digest: ResourceDigest,
        size: ByteCount,
        location: ResourceStoreLocator,
    ) -> None:
        actual_digest = hashlib.sha256(data).hexdigest()
        if len(data) != size or actual_digest != digest:
            raise ResourceCorrupt(
                "Content-addressed Resource integrity mismatch; "
                f"locator={location!r} expected_digest={digest!r} "
                f"actual_digest={actual_digest!r} expected_size={size} "
                f"actual_size={len(data)}"
            )


__all__ = ["ContentAddressedResourceStore", "ContentWriteResult"]
