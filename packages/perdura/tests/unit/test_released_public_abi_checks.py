"""Both unused-callables and abi-reachability obey one released public ABI list."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

from tools.perdura_development.scripts.audits.audit_abi_reachability import (
    main as abi_reachability_main,
)

_REPO_ROOT = Path(__file__).resolve().parents[4]
_UNUSED_CALLABLES_SCRIPT = _REPO_ROOT / ".github/ci/checks/check_unused_callables.py"


def _load_unused_callables_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "test_check_unused_callables_mod", _UNUSED_CALLABLES_SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _seed_synthetic_repo(
    tmp_path: Path, *, abi_source: str, released_names: list[str]
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[tool.perdura.python-paths]\nsource = ["packages/perdura-abi/src", "packages/perdura/src"]\n'
        "[tool.vulture]\nexclude = []\n",
        encoding="utf-8",
    )
    abi_file = tmp_path / "packages/perdura-abi/src/perdura/abi/plugin/sample.py"
    abi_file.parent.mkdir(parents=True, exist_ok=True)
    abi_file.write_text(abi_source, encoding="utf-8")

    consumer = tmp_path / "packages/perdura/src/use.py"
    consumer.parent.mkdir(parents=True, exist_ok=True)
    consumer.write_text(
        "from perdura.abi.plugin.sample import live_helper\n"
        "def run_live() -> int:\n"
        "    return live_helper()\n"
        "run_live()\n",
        encoding="utf-8",
    )

    checks_dir = tmp_path / ".github/ci/checks"
    checks_dir.mkdir(parents=True, exist_ok=True)
    (checks_dir / "unused_callables_allowlist.toml").write_text("", encoding="utf-8")
    quoted = ",\n".join(f'  "{name}"' for name in released_names)
    (checks_dir / "released_public_abi.toml").write_text(
        f'[[group]]\nrelease = "v0.1.4"\nreason = "test"\nnames = [\n{quoted}\n]\n',
        encoding="utf-8",
    )


def _run_both_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[tuple[int, str], tuple[int, str]]:
    unused_mod = _load_unused_callables_module()
    monkeypatch.setattr(
        sys, "argv", ["check_unused_callables", "--repository", str(tmp_path)]
    )
    unused_rc = unused_mod.main()
    unused_out = capsys.readouterr().out

    monkeypatch.setattr(
        sys,
        "argv",
        ["audit_abi_reachability", "--repository", str(tmp_path), "--fail-on-findings"],
    )
    abi_rc = abi_reachability_main()
    abi_out = capsys.readouterr().out
    return (unused_rc, unused_out), (abi_rc, abi_out)


def test_listed_released_public_abi_passes_both_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed_synthetic_repo(
        tmp_path,
        abi_source=(
            "def live_helper() -> int:\n"
            "    return 1\n\n"
            "class ReleasedProto:\n"
            "    def released_method(self) -> None:\n"
            "        return None\n\n"
            "def released_func() -> int:\n"
            "    return 2\n"
        ),
        released_names=[
            "packages/perdura-abi/src/perdura/abi/plugin/sample.py:ReleasedProto",
            "packages/perdura-abi/src/perdura/abi/plugin/sample.py:ReleasedProto.released_method",
            "packages/perdura-abi/src/perdura/abi/plugin/sample.py:released_func",
        ],
    )
    (unused_rc, unused_out), (abi_rc, abi_out) = _run_both_checks(
        tmp_path, monkeypatch, capsys
    )
    assert unused_rc == 0, unused_out
    assert abi_rc == 0, abi_out


def test_missing_listed_symbol_fails_both_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed_synthetic_repo(
        tmp_path,
        abi_source="def live_helper() -> int:\n    return 1\n",
        released_names=[
            "packages/perdura-abi/src/perdura/abi/plugin/sample.py:DeletedSymbol",
        ],
    )
    (unused_rc, unused_out), (abi_rc, abi_out) = _run_both_checks(
        tmp_path, monkeypatch, capsys
    )
    assert unused_rc == 1
    assert "no longer exists" in unused_out
    assert abi_rc == 1
    assert "no longer exists" in abi_out


def test_wildcard_entry_is_rejected_by_both_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed_synthetic_repo(
        tmp_path,
        abi_source="def live_helper() -> int:\n    return 1\n",
        released_names=[
            "packages/perdura-abi/src/perdura/abi/plugin/*.py:*",
        ],
    )
    (unused_rc, unused_out), (abi_rc, abi_out) = _run_both_checks(
        tmp_path, monkeypatch, capsys
    )
    assert unused_rc == 1
    assert "wildcard" in unused_out
    assert abi_rc == 1
    assert "wildcard" in abi_out


def test_unlisted_dead_symbol_still_fails_both_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed_synthetic_repo(
        tmp_path,
        abi_source=(
            "def live_helper() -> int:\n"
            "    return 1\n\n"
            "def truly_dead_helper() -> int:\n"
            "    return 99\n"
        ),
        released_names=[],
    )
    (unused_rc, unused_out), (abi_rc, abi_out) = _run_both_checks(
        tmp_path, monkeypatch, capsys
    )
    assert unused_rc == 1
    assert "truly_dead_helper" in unused_out
    assert abi_rc == 1
    assert "unreachable plugin/sample.py:truly_dead_helper" in abi_out
