from __future__ import annotations

from perdura.plugins.builtin.openai_codex_provider.service import (
    CodexResponsesTerminalEvent,
)


def test_terminal_event_contract_is_explicit() -> None:
    assert {item.value for item in CodexResponsesTerminalEvent} == {
        "response.completed",
        "response.incomplete",
        "response.failed",
        "error",
    }
