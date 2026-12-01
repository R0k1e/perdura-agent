from __future__ import annotations

import time

import pytest
from helpers.process_scratch import process_scratch_for_tests
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.external import PluginExternalSource
from perdura.infra.plugin.external_catalog.installed_cli_source import (
    InstalledCliCatalogSource,
)
from perdura.infra.plugin.package_archive import CanonicalPluginArchiveAdapter


def test_installed_cli_source_owns_only_claude_code_and_codex() -> None:
    source = InstalledCliCatalogSource(package_archive=None, process_registry=None)

    assert source.owned_sources == frozenset(
        {PluginExternalSource.CLAUDE_CODE, PluginExternalSource.CODEX}
    )


@pytest.mark.anyio
async def test_a_missing_cli_reports_unavailable_without_a_marketplace_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Marketplace fetching belongs to `GithubMarketplaceCatalogSource`.

    A CLI-absent Host must not silently keep the old fallback here: this
    adapter only ever reports what the vendor CLI itself lists.
    """

    monkeypatch.setattr(
        "perdura.infra.plugin.external_catalog.installed_cli_source.shutil.which",
        lambda _name: None,
    )
    source = InstalledCliCatalogSource(
        package_archive=CanonicalPluginArchiveAdapter(process_scratch_for_tests()),
        process_registry=None,
    )
    deadline = LocalDeadline(monotonic_at=time.monotonic() + 5.0)

    snapshot = await source.search(query=None, deadline=deadline)

    # This adapter owns only CLAUDE_CODE/CODEX now, so a CLI-absent Host
    # reports zero candidates and no marketplace fallback from here.
    assert snapshot.candidates == ()
    health_by_source = {status.source: status for status in snapshot.sources}
    claude_health = health_by_source[PluginExternalSource.CLAUDE_CODE]
    codex_health = health_by_source[PluginExternalSource.CODEX]
    assert claude_health.available is False
    assert codex_health.available is False
