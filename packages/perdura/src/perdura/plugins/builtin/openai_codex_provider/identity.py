"""Canonical provider identity for the OpenAI Codex subscription provider.

Leaf module so both the service and the media input assembler can name the
provider without importing each other.
"""

from __future__ import annotations

OPENAI_CODEX_PROVIDER = "openai-codex"

__all__ = ["OPENAI_CODEX_PROVIDER"]
