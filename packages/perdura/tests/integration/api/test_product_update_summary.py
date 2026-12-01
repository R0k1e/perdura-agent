"""The Dashboard update check through the real Runtime host.

GitHub is replaced by a local connection double that counts the requests the
Runtime opens; no test here reaches the network.
"""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlparse

import pytest
from helpers.http_sdk_lane_app import headers, open_lane_host
from perdura.contracts.update_surface import ProductSurfaceKind
from perdura.infra import update_surface

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]

_REPOSITORY_ROOT = Path(__file__).resolve().parents[5]
_RELEASES = b'[{"tag_name":"v9.0.0","draft":false,"prerelease":false}]'


class _Response:
    status = 200

    def read(self) -> bytes:
        return _RELEASES


class _CountingConnection:
    opened = 0

    def __init__(self, _host: str, timeout: int) -> None:
        del timeout
        type(self).opened += 1

    def request(self, method: str, path: str, *, headers: dict[str, str]) -> None:
        del method, path, headers

    def getresponse(self) -> _Response:
        return _Response()

    def close(self) -> None:
        return None


def _exact_case_file_exists(root: Path, relative: str) -> bool:
    """Resolve `relative` the way GitHub does: every segment matches exactly."""
    current = root
    for segment in relative.split("/"):
        if not current.is_dir() or segment not in os.listdir(current):
            return False
        current = current / segment
    return current.is_file()


async def test_repeated_update_checks_reuse_one_release_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _CountingConnection.opened = 0
    monkeypatch.setattr(update_surface, "HTTPSConnection", _CountingConnection)

    async with open_lane_host(tmp_path / "instance") as host:
        answers = [
            await host.http.get(
                "/ui-api/v1/product/update-summary",
                params={"surface_kind": surface_kind.value},
                headers=headers(f"update-summary-{index}"),
            )
            for index, surface_kind in enumerate(
                (*ProductSurfaceKind, ProductSurfaceKind.CLI)
            )
        ]

    assert [answer.status_code for answer in answers] == [200] * len(answers)
    assert {answer.json()["latest_product_version"] for answer in answers} == {"9.0.0"}
    assert _CountingConnection.opened == 1


async def test_the_guided_upgrade_guide_names_a_file_in_the_published_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(update_surface, "HTTPSConnection", _CountingConnection)

    async with open_lane_host(tmp_path / "instance") as host:
        answer = await host.http.get(
            "/ui-api/v1/product/update-summary",
            params={"surface_kind": ProductSurfaceKind.CLI.value},
            headers=headers("update-summary-guide"),
        )

    guide = urlparse(answer.json()["guided_upgrade"]["primary_url"])
    _owner, _repository, kind, _branch, *path = guide.path.strip("/").split("/")
    assert guide.netloc == "github.com"
    assert kind == "blob"
    assert _exact_case_file_exists(_REPOSITORY_ROOT, "/".join(path))
