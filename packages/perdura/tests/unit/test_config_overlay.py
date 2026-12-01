"""`~/.perdura/config.yml` supplies required operator-owned runtime values.

These tests pin the rules startup actually enforces: which keys the overlay may
carry, that an absent timeout falls back to the repository default, and that a
rejected overlay is never rewritten. A previous loader accepted a much wider shape, which is why the
documentation drifted into publishing a `models:` block that cannot boot.
"""

from __future__ import annotations

from importlib.resources import as_file, files
from pathlib import Path

import perdura
import pytest
import yaml
from perdura.app.config.provider_app_registry import ProviderAppConfigRegistry
from perdura.infra.config.bootstrap_reader import read_merged_final_bootstrap_config
from perdura.infra.config.paths import (
    default_base_config_path,
    ensure_instance_dir,
    resolve_perdura_paths,
)
from perdura.kernel.config import SecurityConfig


def _closed_registry() -> ProviderAppConfigRegistry:
    registry = ProviderAppConfigRegistry()
    registry.close()
    return registry


def _read(config_path: Path):
    return read_merged_final_bootstrap_config(
        default_base_config_path(),
        config_path,
        providers=_closed_registry(),
    )


def _write_overlay(config_path: Path, payload: dict[str, object]) -> None:
    config_path.write_text(
        yaml.safe_dump(payload, sort_keys=False, allow_unicode=False),
        encoding="utf-8",
    )


def test_packaged_defaults_come_from_the_installed_package(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("PERDURA_INSTANCE_DIR", str(tmp_path / ".perdura"))
    ensure_instance_dir(resolve_perdura_paths(tmp_path))

    default_path = default_base_config_path()

    assert perdura.__file__ is None
    with as_file(files("perdura.infra.config")) as config_package:
        assert default_path == config_package.resolve().parents[1] / "defaults.yml"


def test_absent_overlay_uses_repository_default_operation_timeout(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("PERDURA_INSTANCE_DIR", str(tmp_path / ".perdura"))
    paths = ensure_instance_dir(resolve_perdura_paths(tmp_path))

    assert not paths.config_path.exists()
    config = _read(paths.config_path)

    assert config.runtime.step_execution.runtime_operation_timeout_seconds == 60.0
    assert config.runtime.step_execution.decision_phase_timeout_seconds == 300.0


def test_overlay_overrides_one_leaf_without_restating_its_siblings(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("PERDURA_INSTANCE_DIR", str(tmp_path / ".perdura"))
    paths = ensure_instance_dir(resolve_perdura_paths(tmp_path))
    _write_overlay(
        paths.config_path,
        {
            "runtime": {
                "security": {"max_var_value_len": 45},
                "step_execution": {"runtime_operation_timeout_seconds": 60},
            }
        },
    )

    config = _read(paths.config_path)

    assert config.runtime.security.max_var_value_len == 45
    assert config.runtime.security.step_timeout == 300.0


@pytest.mark.parametrize(
    ("payload", "expected_path"),
    [
        (
            {"models": {"my-model": {"model_name": "provider/model-name"}}},
            "models.my-model.model_name",
        ),
        ({"default_model_id": "my-model"}, "default_model_id"),
        (
            {"backend": {"connections": [{"id": "remote"}]}},
            "backend.connections",
        ),
    ],
)
def test_message_owned_and_unknown_keys_are_rejected(
    tmp_path: Path,
    monkeypatch,
    payload: dict[str, object],
    expected_path: str,
) -> None:
    """Models, the default model, and backend connections are Messages.

    They are not overlay keys, and documenting them as such breaks startup.
    """

    monkeypatch.setenv("PERDURA_INSTANCE_DIR", str(tmp_path / ".perdura"))
    paths = ensure_instance_dir(resolve_perdura_paths(tmp_path))
    _write_overlay(paths.config_path, payload)
    before = paths.config_path.read_bytes()

    with pytest.raises(ValueError, match=expected_path.replace(".", r"\.")):
        _read(paths.config_path)

    assert paths.config_path.read_bytes() == before


def test_unknown_leaf_under_a_legal_section_is_rejected_without_writeback(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("PERDURA_INSTANCE_DIR", str(tmp_path / ".perdura"))
    paths = ensure_instance_dir(resolve_perdura_paths(tmp_path))
    _write_overlay(
        paths.config_path,
        {"runtime": {"security": {"max_var_value_len": 45, "tool_call_timeout": 45}}},
    )
    before = paths.config_path.read_bytes()

    with pytest.raises(ValueError, match=r"runtime\.security\.tool_call_timeout"):
        _read(paths.config_path)

    assert paths.config_path.read_bytes() == before


def test_overlay_supplies_public_base_url(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("PERDURA_INSTANCE_DIR", str(tmp_path / ".perdura"))
    paths = ensure_instance_dir(resolve_perdura_paths(tmp_path))

    _write_overlay(
        paths.config_path,
        {
            "public_base_url": "https://perdura.example",
            "runtime": {"step_execution": {"runtime_operation_timeout_seconds": 60}},
        },
    )

    assert _read(paths.config_path).public_base_url == "https://perdura.example"


def test_shipped_defaults_declare_every_security_field() -> None:
    """The shipped file is the operator-facing list of what can be configured.

    A field the model gained but the file never mentions is invisible to anyone
    reading the file, and nothing else in the suite notices the omission.
    A field excluded from serialization is migration bookkeeping, not a setting.
    """
    with as_file(files("perdura.infra.config")) as config_package:
        defaults_path = config_package.resolve().parents[1] / "defaults.yml"
    declared = set(
        yaml.safe_load(defaults_path.read_text(encoding="utf-8"))["runtime"]["security"]
    )
    operator_fields = {
        name for name, field in SecurityConfig.model_fields.items() if not field.exclude
    }

    assert declared == operator_fields
