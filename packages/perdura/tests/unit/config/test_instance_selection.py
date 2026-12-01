from __future__ import annotations

from pathlib import Path

import pytest
from perdura.infra.config.paths import (
    bind_instance_selection,
    reset_instance_selection,
    resolve_instance_selection,
    resolve_perdura_paths,
)


def test_instance_selection_uses_explicit_environment_and_default_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invocation_dir = tmp_path / "invocation"
    invocation_dir.mkdir()
    environment_root = tmp_path / "environment"
    monkeypatch.setenv("PERDURA_INSTANCE_DIR", str(environment_root))

    explicit = resolve_instance_selection(
        explicit_instance=Path("explicit"),
        invocation_dir=invocation_dir,
    )
    from_environment = resolve_instance_selection(
        explicit_instance=None,
        invocation_dir=invocation_dir,
    )

    assert explicit.explicit is True
    assert explicit.paths.instance_dir == invocation_dir / "explicit"
    assert explicit.paths.config_path == invocation_dir / "explicit" / "config.yml"
    assert from_environment.explicit is False
    assert from_environment.paths.instance_dir == environment_root

    monkeypatch.delenv("PERDURA_INSTANCE_DIR")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    default = resolve_instance_selection(
        explicit_instance=None,
        invocation_dir=invocation_dir,
    )

    assert default.paths.instance_dir == tmp_path / "home" / ".perdura"


def test_relative_environment_instance_resolves_against_invocation_directory_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invocation_dir = tmp_path / "invocation"
    invocation_dir.mkdir()
    monkeypatch.setenv("PERDURA_INSTANCE_DIR", "relative-instance")

    selection = resolve_instance_selection(
        explicit_instance=None,
        invocation_dir=invocation_dir,
    )
    monkeypatch.chdir(tmp_path)

    assert selection.paths.instance_dir == invocation_dir / "relative-instance"
    assert selection.paths.runtime_status_path == (
        invocation_dir / "relative-instance" / "runtime_status.json"
    )


def test_bound_selection_is_the_shared_path_projection_during_dispatch(
    tmp_path: Path,
) -> None:
    selection = resolve_instance_selection(
        explicit_instance=tmp_path / "instance",
        invocation_dir=tmp_path,
    )

    token = bind_instance_selection(selection)
    try:
        assert resolve_perdura_paths() is selection.paths
    finally:
        reset_instance_selection(token)
