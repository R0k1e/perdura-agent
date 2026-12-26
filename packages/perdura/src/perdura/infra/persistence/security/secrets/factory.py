"""Host secret backend factory.

Maps a SecretBackendKind to a concrete ISecretBackend, keeping backend
selection a configuration concern (dictionary dispatch, no branching).
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from pathlib import Path

from perdura.infra.config.paths import KEYRING_INDEX_FILENAME
from perdura.infra.persistence.security.secrets.backend import (
    ISecretBackend,
    LocalSecretBackend,
)
from perdura.infra.persistence.security.secrets.keyring_backend import (
    KeyringSecretBackend,
)
from perdura.primitive.secrets import SecretBackendKind

LOCAL_SECRETS_FILENAME = "secrets.json"

_BUILDERS: dict[SecretBackendKind, Callable[[Path], ISecretBackend]] = {
    SecretBackendKind.LOCAL: lambda secrets_dir: LocalSecretBackend(
        secrets_dir / LOCAL_SECRETS_FILENAME
    ),
    SecretBackendKind.KEYRING: lambda secrets_dir: KeyringSecretBackend(
        secrets_dir / KEYRING_INDEX_FILENAME
    ),
}


def build_secret_backend(kind: SecretBackendKind, secrets_dir: Path) -> ISecretBackend:
    """Construct the configured secret backend rooted at secrets_dir."""
    return _BUILDERS[kind](secrets_dir)


def stored_secret_values(secrets_dir: Path) -> Iterator[str]:
    """Every value kept under secrets_dir, whichever backend is configured now.

    Raises when a store that is there cannot be read whole.
    """

    kinds = [SecretBackendKind.LOCAL]
    if os.path.lexists(secrets_dir / KEYRING_INDEX_FILENAME):
        kinds.append(SecretBackendKind.KEYRING)
    for kind in kinds:
        backend = build_secret_backend(kind, secrets_dir)
        for name in backend.list_names():
            value = backend.get(name)
            if value is not None:
                yield value


__all__ = [
    "build_secret_backend",
    "stored_secret_values",
]
