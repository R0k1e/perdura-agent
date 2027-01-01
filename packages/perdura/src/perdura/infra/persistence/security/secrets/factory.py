"""Host secret backend factory.

Maps a SecretBackendKind to a concrete ISecretBackend, keeping backend
selection a configuration concern (dictionary dispatch, no branching).
"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from pathlib import Path

from perdura.app.secret_reads import from_store
from perdura.infra.config.paths import KEYRING_INDEX_FILENAME
from perdura.infra.persistence.security.secrets.backend import (
    ISecretBackend,
    LocalSecretBackend,
)
from perdura.infra.persistence.security.secrets.keyring_backend import (
    KeyringSecretBackend,
)
from perdura.primitive.durable_io import read_present
from perdura.primitive.secrets import SecretBackendKind

LOCAL_SECRETS_FILENAME = "secrets.json"

_STORES: dict[SecretBackendKind, tuple[str, Callable[[Path], ISecretBackend]]] = {
    SecretBackendKind.LOCAL: (LOCAL_SECRETS_FILENAME, LocalSecretBackend),
    SecretBackendKind.KEYRING: (KEYRING_INDEX_FILENAME, KeyringSecretBackend),
}


def build_secret_backend(kind: SecretBackendKind, secrets_dir: Path) -> ISecretBackend:
    """Construct the configured secret backend rooted at secrets_dir."""
    filename, backend = _STORES[kind]
    return backend(secrets_dir / filename)


def stored_secret_values(secrets_dir: Path) -> tuple[str, ...]:
    """Every value kept under secrets_dir, whichever backend is configured now.

    Raises when a store that is there cannot be read whole.
    """

    return from_store(secrets_dir, partial(_stored_values, secrets_dir))


def _stored_values(secrets_dir: Path) -> tuple[str, ...]:
    values: list[str] = []
    for kind, (filename, _backend) in _STORES.items():
        if read_present(secrets_dir / filename) is None:
            continue
        backend = build_secret_backend(kind, secrets_dir)
        stored = (backend.get(name) for name in backend.list_names())
        values.extend(value for value in stored if value is not None)
    return tuple(values)


__all__ = [
    "build_secret_backend",
    "stored_secret_values",
]
