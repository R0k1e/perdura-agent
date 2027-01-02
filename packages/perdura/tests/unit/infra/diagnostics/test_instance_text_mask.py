"""What masks the texts of a page while the secret store may wait."""

import asyncio
from pathlib import Path

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.waiting_secret_store import WaitingReads, reached
from perdura.infra.config.paths import instance_secrets_dir
from perdura.infra.diagnostics.redaction import InstanceTextMask, redact_text_value
from perdura.infra.persistence.security.secrets.backend import LocalSecretBackend

pytestmark = pytest.mark.anyio

_FIRST, _LATER = "first-fake-value", "later-fake-value"
_TEXT = f"refused {_FIRST} and {_LATER}"


def _store(root: Path) -> LocalSecretBackend:
    store = LocalSecretBackend(instance_secrets_dir(root) / "secrets.json")
    store.set("first", _FIRST)
    return store


async def _shown(mask: InstanceTextMask) -> str:
    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while "withheld" in (text := (await mask.now())(_TEXT)):
            await asyncio.sleep(0.01)
    return text


def test_recognizable_tokens_without_a_registered_value_are_masked() -> None:
    token = "sk-proj-" + "a" * 24
    bearer = "b" * 24
    message = f"Failed with {token}, Bearer {bearer}, at sk-short."
    assert redact_text_value(message, ()) == (
        "Failed with <redacted:credential>, Bearer <redacted:credential>, at sk-short."
    )


async def test_a_page_is_masked_by_a_read_that_began_after_it_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    reads = WaitingReads(monkeypatch, _FIRST)
    mask = InstanceTextMask(tmp_path)
    try:
        before = asyncio.create_task(mask.now())
        await reached(reads.asked)
        store.set("later", _LATER)
        after = [asyncio.create_task(mask.now()) for _page in range(2)]
        await asyncio.sleep(0)
    finally:
        reads.released.set()
    for page in (before, *after):
        assert _FIRST not in (await page)(_TEXT)
    for page in after:
        assert _LATER not in (await page)(_TEXT)
    assert await _shown(mask) == "refused <secret:backend> and <secret:backend>"
    assert reads.on_loop == 0


async def test_only_the_first_page_waits_for_a_store_that_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store(tmp_path)
    reads = WaitingReads(monkeypatch, _FIRST)
    mask = InstanceTextMask(tmp_path)
    loop = asyncio.get_running_loop()
    began = loop.time()
    try:
        for _page in range(60):
            assert (await mask.now())(_TEXT).startswith("This text is withheld until")
        # Each of them would wait a second, and does so for the first one only.
        assert loop.time() - began < 30
    finally:
        reads.released.set()
    assert await _shown(mask) == f"refused <secret:backend> and {_LATER}"
