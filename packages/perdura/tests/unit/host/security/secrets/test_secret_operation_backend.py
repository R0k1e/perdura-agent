"""A secret value is stored once under the revision its write derives."""

from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from perdura.app.secret_operations import SecretBindingKey, SecretBindingOwnerKind
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.operation_backend import (
    SecretOperationBackend,
)
from perdura.primitive.identities import CommandId, SecretRevision


def _binding(
    name: str = "API_KEY",
    owner_kind: SecretBindingOwnerKind = SecretBindingOwnerKind.INSTANCE,
) -> SecretBindingKey:
    return SecretBindingKey(owner_kind=owner_kind, owner_id="owner", name=name)


def _backend(root: Path) -> SecretOperationBackend:
    return SecretOperationBackend(LocalSecretBackend(root / "secrets.json"))


def test_a_repeated_write_keeps_its_revision_across_a_restart(tmp_path: Path) -> None:
    command = CommandId("set")
    revision = _backend(tmp_path).set(command, _binding(), "value")
    reopened = _backend(tmp_path)
    assert reopened.set(command, _binding(), "value") == revision
    assert reopened.resolve(_binding(), revision) == "value"
    assert reopened.resolve(_binding(), SecretRevision("another")) is None


def test_another_value_binding_or_command_gets_another_revision(
    tmp_path: Path,
) -> None:
    backend = _backend(tmp_path)
    revisions = {
        backend.set(CommandId("one"), _binding(), "value"),
        backend.set(CommandId("one"), _binding(), "other"),
        backend.set(CommandId("two"), _binding(), "value"),
        backend.set(CommandId("one"), _binding("OTHER"), "value"),
        backend.set(
            CommandId("one"),
            _binding(owner_kind=SecretBindingOwnerKind.CONTEXT),
            "value",
        ),
        backend.set_generated(CommandId("one"), _binding()),
    }
    assert len(revisions) == 6


def test_a_revision_cannot_be_recomputed_from_a_guessed_value(tmp_path: Path) -> None:
    first = _backend(tmp_path / "a").set(CommandId("set"), _binding(), "value")
    second = _backend(tmp_path / "b").set(CommandId("set"), _binding(), "value")
    assert first != second
    assert str(first) != hashlib.sha256(b"value").hexdigest()


def test_concurrent_generated_writes_share_one_value(tmp_path: Path) -> None:
    backend = _backend(tmp_path)
    with ThreadPoolExecutor(max_workers=4) as workers:
        revisions = set(
            workers.map(
                lambda _: backend.set_generated(CommandId("make"), _binding()), range(8)
            )
        )
    (revision,) = revisions
    value = backend.resolve(_binding(), revision)
    assert value is not None and len(value) >= 32
    reopened = _backend(tmp_path)
    assert reopened.set_generated(CommandId("make"), _binding()) == revision
    assert reopened.resolve(_binding(), revision) == value


def test_unreferenced_values_of_an_earlier_process_are_deleted(tmp_path: Path) -> None:
    earlier = _backend(tmp_path)
    kept = earlier.set(CommandId("kept"), _binding(), "kept")
    lost = earlier.set(CommandId("lost"), _binding(), "lost")
    retried = earlier.set(CommandId("retried"), _binding(), "retried")
    LocalSecretBackend(tmp_path / "secrets.json").set("foreign-name", "foreign")

    backend = _backend(tmp_path)
    assert backend.set(CommandId("retried"), _binding(), "retried") == retried
    live = backend.set(CommandId("live"), _binding("LIVE"), "live")
    backend.delete_unreferenced(frozenset({(_binding(), kept)}))

    assert backend.resolve(_binding(), kept) == "kept"
    assert backend.resolve(_binding(), lost) is None
    assert backend.resolve(_binding(), retried) == "retried"
    assert backend.resolve(_binding("LIVE"), live) == "live"
    store = LocalSecretBackend(tmp_path / "secrets.json")
    assert store.get("foreign-name") == "foreign"
    # The revision key survives, so a retry still derives the same revision.
    assert _backend(tmp_path).set(CommandId("kept"), _binding(), "kept") == kept
