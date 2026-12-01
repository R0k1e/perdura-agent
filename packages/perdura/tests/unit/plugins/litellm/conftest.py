"""Isolation for the process-global LiteLLM model metadata table."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from perdura.plugins.builtin.litellm.sdk import bind as _litellm_bind

litellm = _litellm_bind("litellm")


@pytest.fixture(autouse=True)
def isolated_litellm_model_table(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    table = {
        key: dict(entry) if isinstance(entry, dict) else entry
        for key, entry in litellm.model_cost.items()
    }
    monkeypatch.setattr(litellm, "model_cost", table)
    litellm.register_model({"gpt-4o": dict(litellm.model_cost["gpt-4o"])})
    yield
    monkeypatch.undo()
    litellm.register_model({"gpt-4o": dict(litellm.model_cost["gpt-4o"])})
