from __future__ import annotations

import importlib


def test_importing_http_app_module_exposes_explicit_app_factory_only() -> None:
    module = importlib.import_module("perdura.api.http.app")

    assert callable(module.create_app)
    assert not hasattr(module, "app")
