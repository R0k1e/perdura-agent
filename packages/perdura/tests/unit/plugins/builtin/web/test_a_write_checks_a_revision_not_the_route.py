"""A streamed download is authorized by a permission revision, not by its route."""

import asyncio
import os
from pathlib import Path

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.streaming_origin import StreamingOrigin
from helpers.web_request_execution import web_request_execution
from perdura.abi.context import ContextLifecycle
from perdura.infra.runtime.sandbox import held_filesystem_view

BLOCK = 64 * 1024


async def _part_size(downloads: Path, *, at_least: int) -> int:
    async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while True:
            sizes = [part.stat().st_size for part in downloads.glob("*.part")]
            if sizes and max(sizes) >= at_least:
                return max(sizes)
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_a_context_closing_mid_transfer_stops_the_next_write(
    tmp_path: Path,
) -> None:
    downloads = tmp_path / ".perdura" / "downloads"
    with StreamingOrigin() as origin:
        async with web_request_execution(
            tmp_path,
            {"url": origin.url(f"/gated?count=6&size={BLOCK}")},
            download=True,
        ) as peer:
            await peer.start()
            written = await _part_size(downloads, at_least=BLOCK)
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
            origin.release.set()
            finished = asyncio.ensure_future(peer.result())
            peak = written
            async with asyncio.timeout(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while not finished.done():
                    for part in downloads.glob("*.part"):
                        try:
                            peak = max(peak, part.stat().st_size)
                        except FileNotFoundError:
                            pass
                    await asyncio.sleep(0)
            with pytest.raises(Exception):
                finished.result()
            assert peak == written
            assert list(downloads.iterdir()) == []


@pytest.mark.asyncio
async def test_a_directory_swapped_for_a_symlink_mid_transfer_is_not_followed(
    tmp_path: Path,
) -> None:
    downloads = tmp_path / ".perdura" / "downloads"
    outside = tmp_path / "outside"
    outside.mkdir()
    with StreamingOrigin() as origin:
        async with web_request_execution(
            tmp_path,
            {"url": origin.url(f"/gated?count=4&size={BLOCK}")},
            download=True,
        ) as peer:
            await peer.start()
            await _part_size(downloads, at_least=BLOCK)
            moved = tmp_path / "moved-downloads"
            downloads.rename(moved)
            os.symlink(outside, downloads)
            origin.release.set()
            with pytest.raises(Exception):
                await peer.result()
    assert list(outside.iterdir()) == []
    assert not any(
        path.name == "gated" and path.stat().st_size for path in moved.iterdir()
    )


@pytest.mark.asyncio
async def test_route_walks_do_not_grow_with_the_length_of_the_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    walks = 0
    walk = held_filesystem_view.walk_anchored

    def counted(*args, **kwargs):
        nonlocal walks
        walks += 1
        return walk(*args, **kwargs)

    monkeypatch.setattr(held_filesystem_view, "walk_anchored", counted)
    totals = []
    for index, blocks in enumerate((2, 40)):
        walks = 0
        with StreamingOrigin() as origin:
            async with web_request_execution(
                tmp_path / f"body-{index}",
                {"url": origin.url(f"/blocks?count={blocks}&size={BLOCK}")},
                download=True,
            ) as peer:
                await peer.start()
                downloaded = Path(await peer.result())
                assert downloaded.stat().st_size == blocks * BLOCK
        totals.append(walks)
    assert totals[0] == totals[1]
