"""Instance administration keeps the marketplace's conditional-fetch evidence."""

from pathlib import Path

import pytest
from perdura import __main__ as cli_entrypoint
from perdura.infra.config.paths import build_instance_paths
from perdura.infra.persistence.instance.store_layout import instance_cache_root
from perdura.infra.plugin.external_catalog.manifest_cache import (
    EXTERNAL_CATALOG_AREA,
    MANIFEST_CACHE_KEY,
    hold_manifest_cache,
)
from perdura.infra.runtime.instance_cache import InstanceCache
from perdura.infra.setup.playwright_runtime_probe import (
    PlaywrightProbeResult,
    PlaywrightProbeStatus,
)
from perdura.infra.setup.runtime_checks import run_runtime_checks

pytestmark = pytest.mark.contract_family("cli.public")


class ReadyPlaywrightProbe:
    def probe(self) -> PlaywrightProbeResult:
        return PlaywrightProbeResult(
            status=PlaywrightProbeStatus.OK,
            package_version="1.58.0",
            executable_path="/runtime/chromium",
            reason=None,
        )


@pytest.mark.parametrize("operation", ["provider", "runtime-check"])
def test_instance_administration_retains_marketplace_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    paths = build_instance_paths(repo_root=tmp_path, instance_dir=tmp_path / "instance")
    root = instance_cache_root(paths.instance_dir)
    url = "https://marketplace.example/manifest.json"
    with InstanceCache.open(root) as cache:
        manifests = hold_manifest_cache(
            cache.area(EXTERNAL_CATALOG_AREA),
            configured_urls=frozenset({url}),
            body_limit=1024,
            storage_guard=lambda: None,
        )
        original = manifests.store(
            url, etag='"version-1"', last_modified=None, content=b'{"plugins": []}'
        )
    if operation == "provider":
        assert (
            cli_entrypoint.main(
                ["--instance", str(paths.instance_dir), "provider", "list"]
            )
            == 0
        )
    else:
        checks = run_runtime_checks(
            paths,
            dashboard_assets_dir=tmp_path / "assets",
            playwright_probe=ReadyPlaywrightProbe(),
        )
        assert any(check.name == "sandbox" for check in checks)
    with InstanceCache.open(
        root, keep={EXTERNAL_CATALOG_AREA: (MANIFEST_CACHE_KEY,)}
    ) as cache:
        manifests = hold_manifest_cache(
            cache.area(EXTERNAL_CATALOG_AREA),
            configured_urls=frozenset({url}),
            body_limit=1024,
            storage_guard=lambda: None,
        )
        assert manifests.load(url) == original
