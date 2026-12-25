"""Preparation judges an npm install by what each installed package states."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools.perdura_development.scripts.validation.dashboard_release_input import (
    NpmInstall,
    NpmInstallState,
)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.mark.parametrize(
    ("installed", "state"),
    (
        ("2.0.0", NpmInstallState.SATISFIED),
        ("1.0.0", NpmInstallState.UNSATISFIED),
        (None, NpmInstallState.UNSATISFIED),
    ),
    ids=("locked", "older", "absent"),
)
def test_an_install_is_judged_by_its_package_not_by_the_npm_record(
    tmp_path: Path, installed: str | None, state: NpmInstallState
) -> None:
    pinned = {"packages": {"": {}, "node_modules/library": {"version": "2.0.0"}}}
    _write_json(tmp_path / "package-lock.json", pinned)
    # A lock-only update leaves npm's record naming the version nobody installed.
    _write_json(tmp_path / "node_modules/.package-lock.json", pinned)
    if installed is not None:
        _write_json(
            tmp_path / "node_modules/library/package.json", {"version": installed}
        )

    assert NpmInstall(checkout_root=tmp_path).state() is state
