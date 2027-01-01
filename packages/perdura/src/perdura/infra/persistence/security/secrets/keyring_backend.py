"""Freedesktop Secret Service (OS keyring) backend for the host secret catalog.

Stores secret values in the operating system keyring via the `keyring` library
(SecretStorage / D-Bus on Linux). The keyring API cannot enumerate stored names,
so a non-sensitive name index is kept alongside it as plaintext JSON.
"""

from __future__ import annotations

from pathlib import Path

import keyring
from keyring.backends import fail
from perdura.infra.persistence.security.secrets.secret_io import write_owner_only_text
from perdura.primitive.durable_io import read_present
from perdura.primitive.json import dump_json, load_json

KEYRING_SERVICE = "perdura"


def keyring_available() -> bool:
    """Report whether a usable OS keyring backend is currently available.

    The keyring library selects the highest-priority viable backend and returns
    a fail.Keyring sentinel when none is usable (no unlocked Secret Service /
    Keychain / Credential Locker), so this check needs no side-effecting probe.
    """
    return not isinstance(keyring.get_keyring(), fail.Keyring)


class KeyringSecretBackend:
    """Persist named secrets in the OS keyring with a local name index.

    Construction fails fast when no usable OS keyring backend is available
    (for example a headless host without an unlocked Secret Service), so secrets
    are never silently written to an unintended location.
    """

    def __init__(self, index_path: Path) -> None:
        if not keyring_available():
            active = type(keyring.get_keyring()).__name__
            raise RuntimeError(
                "KeyringSecretBackend.__init__: no usable OS keyring backend is "
                f"available (active={active}); a "
                "running, unlocked Secret Service (e.g. gnome-keyring/KWallet over "
                "D-Bus) is required. Select a different secret_backend for headless "
                "hosts."
            )
        self._index_path = index_path

    def get(self, name: str) -> str | None:
        return keyring.get_password(KEYRING_SERVICE, name)

    def list_names(self) -> list[str]:
        return self._read_index()

    def set(self, name: str, value: str) -> None:
        # Listed first: a value the keyring holds unlisted would never be found.
        names = set(self._read_index())
        names.add(name)
        self._write_index(sorted(names))
        keyring.set_password(KEYRING_SERVICE, name, value)

    def delete(self, name: str) -> None:
        if keyring.get_password(KEYRING_SERVICE, name) is not None:
            keyring.delete_password(KEYRING_SERVICE, name)
        names = set(self._read_index())
        names.discard(name)
        self._write_index(sorted(names))

    def _read_index(self) -> list[str]:
        raw = read_present(self._index_path)
        if raw is None:
            return []
        loaded = load_json(raw.decode("utf-8"))
        if not isinstance(loaded, list):
            raise ValueError(
                "KeyringSecretBackend._read_index: index file must contain a JSON "
                f"array path={self._index_path!s}, actual_type={type(loaded).__name__}"
            )
        result: list[str] = []
        for item in loaded:
            if not isinstance(item, str):
                raise ValueError(
                    "KeyringSecretBackend._read_index: index entries must be strings "
                    f"path={self._index_path!s}, item_type={type(item).__name__}"
                )
            result.append(item)
        return sorted(result)

    def _write_index(self, names: list[str]) -> None:
        write_owner_only_text(self._index_path, dump_json(names))


__all__ = ["KEYRING_SERVICE", "KeyringSecretBackend"]
