"""Local secret backend for host-managed credential persistence."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from perdura.infra.persistence.security.secrets.secret_io import (
    secret_writer_lock,
    write_owner_only_text,
)
from perdura.primitive.durable_io import read_present
from perdura.primitive.json import dump_json, load_json


class ISecretBackend(Protocol):
    """Persistent plaintext store keyed by an opaque owner-scoped backend name.

    Implementations are the single authoritative store for secret plaintext; no
    value is sourced from process environment variables.
    """

    def get(self, name: str) -> str | None: ...

    def list_names(self) -> list[str]: ...

    def set(self, name: str, value: str) -> None: ...

    def delete(self, name: str) -> None: ...


class LocalSecretBackend:
    """Persist named secrets in a host-owned JSON file.

    This backend is intentionally outside mailbox/history persistence. The file
    contains plaintext values because no process-wide encryption key is currently
    configured; filesystem permissions are tightened to owner read/write.
    """

    def __init__(self, path: Path) -> None:
        self._path = path

    def get(self, name: str) -> str | None:
        return self._load().get(name)

    def list_names(self) -> list[str]:
        return sorted(self._load())

    def set(self, name: str, value: str) -> None:
        with secret_writer_lock(self._path):
            data = self._load()
            data[name] = value
            self._save(data)

    def delete(self, name: str) -> None:
        with secret_writer_lock(self._path):
            data = self._load()
            data.pop(name, None)
            self._save(data)

    def _load(self) -> dict[str, str]:
        raw = read_present(self._path)
        if raw is None:
            return {}
        loaded = load_json(raw.decode("utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError(
                "LocalSecretBackend._load: secrets file must contain a JSON object "
                f"path={self._path!s}, actual_type={type(loaded).__name__}"
            )
        result: dict[str, str] = {}
        for key, value in loaded.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise ValueError(
                    "LocalSecretBackend._load: secrets file entries must be string pairs "
                    f"path={self._path!s}, key_type={type(key).__name__}, "
                    f"value_type={type(value).__name__}"
                )
            result[key] = value
        return result

    def _save(self, data: dict[str, str]) -> None:
        write_owner_only_text(self._path, dump_json(data))


__all__ = ["ISecretBackend", "LocalSecretBackend"]
