"""Submitted search reports bounded canonical candidate traversal honestly."""

import os
from collections.abc import Iterator
from pathlib import Path
from types import TracebackType

import pytest
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import scripted_inference
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]


async def test_search_miss_bounds_flat_directory_candidates_and_reports_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(store_root, monkeypatch, ()):
        async with open_lane_host(store_root) as host:
            created = await host.http.post(
                "/ui-api/v1/contexts",
                json={"name": "Search source"},
                headers={"Idempotency-Key": "bounded-search-owner"},
            )
            assert created.status_code == 200, created.text
            owner = ContextId(created.json()["context_id"])
            workspace = context_workspace_root(store_root, owner)
            workspace.mkdir(parents=True, exist_ok=True)
            (workspace / "needle-report.txt").write_text("Report", encoding="utf-8")
            complete = await host.http.get(
                "/ui-api/v1/search", params={"q": "needle-report"}
            )
            assert complete.status_code == 200, complete.text
            assert complete.json()["incomplete"] is False
            assert [
                (hit["context_id"], hit["path"]) for hit in complete.json()["files"]
            ] == [(owner, "needle-report.txt")]
            (workspace / "needle-report.txt").unlink()
            for index in range(2000):
                (workspace / f"ordinary-{index}.txt").touch()

            original_scandir = os.scandir
            examined: list[str] = []

            class ObservedScandir(Iterator[os.DirEntry[str]]):
                def __init__(self, path: str | Path | int) -> None:
                    self._entries = original_scandir(path)
                    self._tracked = (
                        os.path.samestat(os.fstat(path), workspace.stat())
                        if isinstance(path, int)
                        else Path(path) == workspace
                    )

                def __next__(self) -> os.DirEntry[str]:
                    entry = next(self._entries)
                    if self._tracked:
                        examined.append(entry.name)
                    return entry

                def __enter__(self) -> "ObservedScandir":
                    return self

                def __exit__(
                    self,
                    exception_type: type[BaseException] | None,
                    exception: BaseException | None,
                    traceback: TracebackType | None,
                ) -> None:
                    self.close()

                def close(self) -> None:
                    self._entries.close()

            with monkeypatch.context() as observation:
                observation.setattr(os, "scandir", ObservedScandir)
                response = await host.http.get(
                    "/ui-api/v1/search",
                    params={"q": "not-recorded-anywhere"},
                )
            assert response.status_code == 200, response.text
            assert response.json()["files"] == []
            assert 0 < len(examined) < 2000
            assert response.json()["incomplete"] is True
