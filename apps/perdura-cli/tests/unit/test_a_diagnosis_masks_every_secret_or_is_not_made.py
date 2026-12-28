"""A diagnosis leaves only when every secret Perdura keeps can be masked in it."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from zipfile import ZipFile

import keyring
import pytest
from helpers.http_sdk_lane_app import headers, open_lane_host
from keyring import backend
from keyring.errors import KeyringLocked
from perdura.cli.composition.diagnostic import run_diagnose
from perdura.infra.config.paths import build_instance_paths, instance_secrets_dir
from perdura.infra.diagnostics.redaction import InstanceTextMask
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.persistence.security.secrets.factory import build_secret_backend
from perdura.primitive.secrets import SecretBackendKind

_SECRET = "a-stored-credential-value"  # pragma: allowlist secret


class _Keyring(backend.KeyringBackend):
    priority = 1
    locked = False

    def __init__(self) -> None:
        super().__init__()
        self.values: dict[str, str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        if self.locked:
            raise KeyringLocked("the keyring is locked")
        return self.values.get(username)

    def set_password(self, service: str, username: str, password: str) -> None:
        self.values[username] = password


@pytest.fixture
def os_keyring():
    previous, active = keyring.get_keyring(), _Keyring()
    keyring.set_keyring(active)
    yield active
    keyring.set_keyring(previous)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    store_root = tmp_path / "instance"
    log = store_root / "_instance" / "logs" / "host.log"
    log.parent.mkdir(parents=True)
    log.write_text(f"the provider refused {_SECRET}\n", encoding="utf-8")
    return store_root


def _diagnose(root: Path, context_id: str | None = None) -> tuple[int, Path]:
    output = root.parent / "diagnosis.zip"
    paths = build_instance_paths(repo_root=root.parent, instance_dir=root)
    return run_diagnose(paths=paths, context_id=context_id, output=output), output


def _cannot_be_read(path: Path) -> None:
    """A link to itself, which stops every reader, root included."""

    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    path.symlink_to(path)


def _unreadable_file(root: Path) -> None:
    _cannot_be_read(instance_secrets_dir(root) / "secrets.json")


def _damaged_file(root: Path) -> None:
    path = instance_secrets_dir(root) / "secrets.json"
    path.parent.mkdir(parents=True)
    path.write_text(f'{{"key": "{_SECRET}"', encoding="utf-8")


def _unreadable_token(root: Path) -> None:
    InstanceApiToken(root).ensure()
    _cannot_be_read(InstanceApiToken(root).path)


@pytest.mark.parametrize("context_id", [None, "absent"])
@pytest.mark.parametrize("spoil", [_unreadable_file, _damaged_file, _unreadable_token])
def test_a_diagnosis_that_cannot_mask_is_not_written(
    root: Path,
    spoil: Callable[[Path], None],
    context_id: str | None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    spoil(root)
    code, output = _diagnose(root, context_id)
    told = json.loads(capsys.readouterr().err)
    assert (code, output.exists()) == (1, False)
    assert told["error_code"] == "secrets_unreadable"
    assert "could not be read" in told["reason"]
    assert _SECRET not in told["reason"]
    withheld = asyncio.run(InstanceTextMask(root).now())(f"refused {_SECRET}")
    assert withheld.startswith("This text is withheld.")
    assert _SECRET not in withheld


@pytest.mark.parametrize("kind", list(SecretBackendKind))
def test_the_secrets_of_every_store_are_masked(
    root: Path, kind: SecretBackendKind, os_keyring: _Keyring
) -> None:
    build_secret_backend(kind, instance_secrets_dir(root)).set("key", _SECRET)
    code, output = _diagnose(root)
    assert code == 0
    with ZipFile(output) as archive:
        assert "the provider refused <secret:backend>" in (
            archive.read("host.log").decode()
        )


def test_a_locked_keyring_stops_the_diagnosis(
    root: Path, os_keyring: _Keyring, capsys: pytest.CaptureFixture[str]
) -> None:
    build_secret_backend(SecretBackendKind.KEYRING, instance_secrets_dir(root)).set(
        "key", _SECRET
    )
    os_keyring.locked = True
    code, output = _diagnose(root)
    assert (code, output.exists()) == (1, False)
    assert json.loads(capsys.readouterr().err)["error_code"] == "secrets_unreadable"


@pytest.mark.parametrize("context_id", [None, "absent"])
def test_missing_store_after_a_binding_stops_the_diagnosis(
    root: Path, context_id: str | None, capsys: pytest.CaptureFixture[str]
) -> None:
    async def bind() -> None:
        async with open_lane_host(root) as host:
            reply = await host.http.patch(
                "/ui-api/v1/settings/instance/secrets/GLOBAL_TOKEN",
                json={"decision": "bind", "value": _SECRET},
                headers=headers("stored", "stored"),
            )
            assert reply.status_code == 200, reply.text

    asyncio.run(bind())
    (instance_secrets_dir(root) / "secrets.json").unlink()
    capsys.readouterr()
    code, output = _diagnose(root, context_id)
    assert (code, output.exists()) == (1, False)
    told = json.loads(capsys.readouterr().err)
    assert told["error_code"] == "secrets_unreadable"
    assert "missing" in told["reason"]
    assert _SECRET not in told["reason"]
    mask = asyncio.run(InstanceTextMask(root).now())
    assert _SECRET not in mask("refused " + _SECRET)


def test_no_secret_store_or_record_leaves_the_diagnosis_available(root: Path) -> None:
    code, output = _diagnose(root)
    assert (code, output.exists()) == (0, True)
