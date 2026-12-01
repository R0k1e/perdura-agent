"""A download writes only through the route its admission verified, in every phase."""

import asyncio
import os
from pathlib import Path

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.streaming_origin import StreamingOrigin
from helpers.web_request_execution import web_request_execution
from perdura.abi.context import ContextLifecycle

BLOCK = 64 * 1024


def _tree(path: Path) -> list[str]:
    return sorted(str(item.relative_to(path)) for item in path.rglob("*"))


async def _part_size(downloads: Path, *, at_least: int) -> int:
    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while True:
            sizes = [part.stat().st_size for part in downloads.glob("*.part")]
            if sizes and max(sizes) >= at_least:
                return max(sizes)
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [False, True])
async def test_the_downloads_directory_swapped_after_admission_is_not_followed(
    tmp_path: Path, existing: bool
) -> None:
    downloads = tmp_path / ".perdura" / "downloads"
    outside = tmp_path / "outside"
    outside.mkdir()
    if existing:
        downloads.mkdir(parents=True)
    with StreamingOrigin() as origin:
        async with web_request_execution(
            tmp_path,
            {"url": origin.url("/blocks?count=1&size=1024")},
            download=True,
        ) as peer:
            if downloads.exists():
                downloads.rename(tmp_path / "moved-downloads")
            os.symlink(outside, downloads)
            with pytest.raises(OSError):
                await peer.start()
    assert _tree(outside) == []


@pytest.mark.asyncio
async def test_an_ancestor_swapped_after_admission_is_not_followed(
    tmp_path: Path,
) -> None:
    private = tmp_path / ".perdura"
    outside = tmp_path / "outside"
    (outside / "downloads").mkdir(parents=True)
    (private / "downloads").mkdir(parents=True)
    with StreamingOrigin() as origin:
        async with web_request_execution(
            tmp_path,
            {"url": origin.url("/blocks?count=1&size=1024")},
            download=True,
        ) as peer:
            private.rename(tmp_path / "moved-private")
            os.symlink(outside, private)
            with pytest.raises(OSError):
                await peer.start()
    assert _tree(outside) == ["downloads"]


@pytest.mark.asyncio
async def test_an_ancestor_swapped_mid_transfer_publishes_nothing_outside(
    tmp_path: Path,
) -> None:
    private = tmp_path / ".perdura"
    downloads = private / "downloads"
    outside = tmp_path / "outside"
    (outside / "downloads").mkdir(parents=True)
    with StreamingOrigin() as origin:
        async with web_request_execution(
            tmp_path,
            {"url": origin.url(f"/gated?count=4&size={BLOCK}")},
            download=True,
        ) as peer:
            await peer.start()
            await _part_size(downloads, at_least=BLOCK)
            private.rename(tmp_path / "moved-private")
            os.symlink(outside, private)
            origin.release.set()
            with pytest.raises(Exception):
                await peer.result()
    assert _tree(outside) == ["downloads"]
    assert not any(
        item.stat().st_size for item in (tmp_path / "moved-private").rglob("gated")
    )


@pytest.mark.asyncio
async def test_a_destination_outside_every_source_binding_is_refused_at_admission(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    outside.mkdir()
    downloads = workspace / ".perdura" / "downloads"
    downloads.parent.mkdir(parents=True)
    os.symlink(outside, downloads)
    with StreamingOrigin() as origin:
        with pytest.raises(PermissionError):
            async with web_request_execution(
                workspace,
                {"url": origin.url("/blocks?count=1&size=1024")},
                download=True,
            ):
                pass
    assert _tree(outside) == []


@pytest.mark.asyncio
async def test_a_context_closing_between_admission_and_start_writes_nothing(
    tmp_path: Path,
) -> None:
    downloads = tmp_path / ".perdura" / "downloads"
    with StreamingOrigin() as origin:
        async with web_request_execution(
            tmp_path,
            {"url": origin.url("/blocks?count=1&size=1024")},
            download=True,
        ) as peer:
            record = peer.boundary.state.record
            peer.boundary.state = peer.boundary.state.model_copy(
                update={
                    "record": record.model_copy(
                        update={
                            "revision": record.revision + 1,
                            "lifecycle": ContextLifecycle.CLOSING,
                        }
                    )
                }
            )
            with pytest.raises(PermissionError):
                await peer.start()
    assert not downloads.exists() or _tree(downloads) == []
