"""A diagnosis leaves only when the secrets Perdura keeps in files can be masked."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path

import pytest
from perdura.cli.composition.diagnostic import run_diagnose
from perdura.infra.config.paths import build_instance_paths, instance_secrets_dir
from perdura.infra.diagnostics.redaction import InstanceTextMask
from perdura.infra.persistence.security.api_token import InstanceApiToken

_SECRET = "a-stored-credential-value"  # pragma: allowlist secret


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
    mask = asyncio.run(InstanceTextMask(root).now())
    withheld = mask(f"refused {_SECRET}")
    assert withheld.startswith("This text is withheld.")
    assert _SECRET not in withheld
