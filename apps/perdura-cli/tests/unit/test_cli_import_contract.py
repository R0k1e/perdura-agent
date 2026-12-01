from __future__ import annotations

import importlib

import pytest


def test_importing_perdura_main_does_not_hit_sandbox_circular_import() -> None:
    module = importlib.import_module("perdura.__main__")

    assert callable(module.main)


def test_perdura_main_rejects_python_older_than_3_13(monkeypatch) -> None:
    module = importlib.import_module("perdura.__main__")
    monkeypatch.setattr(module.sys, "version_info", (3, 12, 9))

    with pytest.raises(RuntimeError, match=r"Perdura requires Python 3\.13\+"):
        module.main([])
