"""Pluggable secret backend contract tests: local, keyring, factory."""

from __future__ import annotations

import tempfile
from pathlib import Path

import keyring
import pytest
from hypothesis import given
from hypothesis import strategies as st
from keyring import backend
from keyring.backends import fail
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend
from perdura.infra.persistence.security.secrets.factory import (
    build_secret_backend,
)
from perdura.infra.persistence.security.secrets.keyring_backend import (
    KEYRING_SERVICE,
    KeyringSecretBackend,
)
from perdura.primitive.secrets import SecretBackendKind


class InMemoryKeyring(backend.KeyringBackend):
    """A process-local keyring used to exercise KeyringSecretBackend offline."""

    priority = 1

    def __init__(self) -> None:
        super().__init__()
        self._store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self._store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self._store[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self._store.pop((service, username), None)


@pytest.fixture
def memory_keyring():
    previous = keyring.get_keyring()
    active = InMemoryKeyring()
    keyring.set_keyring(active)
    yield active
    keyring.set_keyring(previous)


def _local_backend(directory: Path) -> LocalSecretBackend:
    return LocalSecretBackend(directory / "secrets.json")


@pytest.mark.parametrize(
    ("kind", "stored"),
    [
        (SecretBackendKind.LOCAL, "secrets.json"),
        (SecretBackendKind.KEYRING, "keyring_index.json"),
    ],
)
def test_a_new_secret_is_not_written_over_ones_that_cannot_be_read(
    tmp_path: Path,
    memory_keyring: InMemoryKeyring,
    kind: SecretBackendKind,
    stored: str,
) -> None:
    unreadable = tmp_path / stored
    unreadable.symlink_to(unreadable)
    with pytest.raises(OSError):
        build_secret_backend(kind, tmp_path).set("new", "value")
    assert unreadable.is_symlink()


class TestLocalSecretBackend:
    def test_set_get_roundtrip(self, tmp_path):
        backend_under_test = _local_backend(tmp_path)

        backend_under_test.set("API_KEY", "sk-secret-123")

        assert backend_under_test.get("API_KEY") == "sk-secret-123"

    def test_get_missing_returns_none(self, tmp_path):
        assert _local_backend(tmp_path).get("ABSENT") is None

    def test_delete_removes_value(self, tmp_path):
        backend_under_test = _local_backend(tmp_path)
        backend_under_test.set("K", "v")

        backend_under_test.delete("K")

        assert backend_under_test.get("K") is None
        assert backend_under_test.list_names() == []

    def test_list_names_sorted(self, tmp_path):
        backend_under_test = _local_backend(tmp_path)
        backend_under_test.set("B", "1")
        backend_under_test.set("A", "2")

        assert backend_under_test.list_names() == ["A", "B"]

    def test_new_instance_reads_persisted_values(self, tmp_path):
        first = _local_backend(tmp_path)
        first.set("API_KEY", "persisted")

        second = _local_backend(tmp_path)

        assert second.get("API_KEY") == "persisted"

    @given(
        st.dictionaries(
            st.text(min_size=1).filter(lambda key: key.strip() == key and key.strip()),
            st.text(),
            max_size=8,
        )
    )
    def test_roundtrip_property(self, data):
        with tempfile.TemporaryDirectory() as raw_dir:
            backend_under_test = _local_backend(Path(raw_dir))
            for name, value in data.items():
                backend_under_test.set(name, value)

            assert backend_under_test.list_names() == sorted(data)
            for name, value in data.items():
                assert backend_under_test.get(name) == value


class TestKeyringSecretBackend:
    def test_set_get_roundtrip(self, tmp_path, memory_keyring):
        backend_under_test = KeyringSecretBackend(tmp_path / "index.json")

        backend_under_test.set("API_KEY", "sk-keyring")

        assert backend_under_test.get("API_KEY") == "sk-keyring"
        assert memory_keyring.get_password(KEYRING_SERVICE, "API_KEY") == "sk-keyring"

    def test_list_names_tracks_index(self, tmp_path, memory_keyring):
        backend_under_test = KeyringSecretBackend(tmp_path / "index.json")
        backend_under_test.set("B", "1")
        backend_under_test.set("A", "2")

        assert backend_under_test.list_names() == ["A", "B"]

    def test_index_persists_across_instances(self, tmp_path, memory_keyring):
        first = KeyringSecretBackend(tmp_path / "index.json")
        first.set("TOKEN", "t")

        second = KeyringSecretBackend(tmp_path / "index.json")

        assert second.list_names() == ["TOKEN"]
        assert second.get("TOKEN") == "t"

    def test_delete_removes_from_keyring_and_index(self, tmp_path, memory_keyring):
        backend_under_test = KeyringSecretBackend(tmp_path / "index.json")
        backend_under_test.set("K", "v")

        backend_under_test.delete("K")

        assert backend_under_test.get("K") is None
        assert backend_under_test.list_names() == []

    def test_delete_absent_is_idempotent(self, tmp_path, memory_keyring):
        backend_under_test = KeyringSecretBackend(tmp_path / "index.json")

        backend_under_test.delete("NEVER_SET")

        assert backend_under_test.list_names() == []

    def test_index_file_is_owner_only(self, tmp_path, memory_keyring):
        backend_under_test = KeyringSecretBackend(tmp_path / "index.json")

        backend_under_test.set("K", "v")

        assert (tmp_path / "index.json").stat().st_mode & 0o777 == 0o600

    def test_construction_fails_without_usable_keyring(self, tmp_path, monkeypatch):
        monkeypatch.setattr(keyring, "get_keyring", fail.Keyring)

        with pytest.raises(RuntimeError, match="no usable OS keyring backend"):
            KeyringSecretBackend(tmp_path / "index.json")


class TestSecretBackendFactory:
    def test_local_kind(self, tmp_path):
        built = build_secret_backend(SecretBackendKind.LOCAL, tmp_path)

        assert isinstance(built, LocalSecretBackend)
        built.set("K", "v")
        assert built.get("K") == "v"

    def test_keyring_kind(self, tmp_path, memory_keyring):
        built = build_secret_backend(SecretBackendKind.KEYRING, tmp_path)

        assert isinstance(built, KeyringSecretBackend)
        built.set("K", "v")
        assert built.get("K") == "v"
