"""The Instance cache's one rule: held entries stay, unheld ones may go."""

from __future__ import annotations

import threading
from contextlib import ExitStack
from pathlib import Path

import anyio
import psutil
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.infra.runtime.cache_entry_lock import hold_existing_cache_entry
from perdura.infra.runtime.instance_cache import (
    DISCARDED_AREA,
    CacheEntryCorrupt,
    InstanceCache,
)
from perdura.infra.runtime.process_scratch import open_process_scratch
from perdura.infra.runtime.tree_discard import TreeDiscard

_AREA = "fixture-area"
_KEY = "fixture-key"


def _build(target: Path) -> None:
    target.mkdir()
    (target / "value").write_text("derived", encoding="utf-8")


def _verify(entry: Path) -> bool:
    value = entry / "value"
    return value.is_file() and value.read_text(encoding="utf-8") == "derived"


def _lock_descriptors(area_root: Path) -> int:
    """How many descriptors this process holds open on the area's lock files."""

    return sum(
        1
        for opened in psutil.Process().open_files()
        if Path(opened.path).parent == area_root.resolve()
        and opened.path.endswith(".lock")
    )


def _names(root: Path) -> list[str]:
    return sorted(child.name for child in root.iterdir())


def test_an_existing_entry_can_be_leased_through_a_read_only_lock(
    tmp_path: Path,
) -> None:
    with InstanceCache.open(tmp_path / "cache") as cache:
        area = cache.area(_AREA)
        with area.hold(_KEY, build=_build, verify=_verify) as entry:
            lock = area.lock_path(_KEY)
            lock.chmod(0o444)
            try:
                with hold_existing_cache_entry(entry, lock) as retained:
                    assert _verify(retained)
            finally:
                lock.chmod(0o600)


@pytest.mark.parametrize("unsearchable_work", (False, True))
def test_a_held_entry_survives_another_open_and_an_unheld_one_is_reclaimed(
    tmp_path: Path,
    unsearchable_work: bool,
) -> None:
    root = tmp_path / "cache"
    blocked: Path | None = None
    try:
        with InstanceCache.open(root) as first:
            area = first.area(_AREA)
            with area.hold(_KEY, build=_build, verify=_verify) as entry:
                if unsearchable_work:
                    blocked = entry / "work" / "work"
                    blocked.mkdir(parents=True)
                    blocked.chmod(0)
                with InstanceCache.open(root):
                    assert _verify(entry)
            with InstanceCache.open(root):
                reclaimed = _names(area.root)
    finally:
        if blocked is not None and blocked.exists():
            blocked.chmod(0o700)

    assert reclaimed == []


def test_an_entry_failing_verification_is_rebuilt_when_unheld(tmp_path: Path) -> None:
    root = tmp_path / "cache"
    with InstanceCache.open(root, keep={_AREA: (_KEY,)}) as cache:
        area = cache.area(_AREA)
        with area.hold(_KEY, build=_build, verify=_verify) as entry:
            pass
        (entry / "value").write_text("tampered", encoding="utf-8")
        with area.hold(_KEY, build=_build, verify=_verify) as rebuilt:
            assert _verify(rebuilt)


def test_an_entry_failing_verification_while_held_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "cache"
    with InstanceCache.open(root) as cache:
        area = cache.area(_AREA)
        with area.hold(_KEY, build=_build, verify=_verify) as entry:
            (entry / "value").write_text("tampered", encoding="utf-8")
            with pytest.raises(CacheEntryCorrupt):
                with area.hold(_KEY, build=_build, verify=_verify):
                    pass


def test_a_process_scratch_lease_leaves_with_its_holder(tmp_path: Path) -> None:
    root = tmp_path / "cache"
    with InstanceCache.open(root) as cache:
        with open_process_scratch(cache) as scratch:
            kept = scratch.directory("kept-")
            with InstanceCache.open(root):
                assert kept.is_dir()
        remaining = _names(scratch.root.parent)

    assert remaining == []


def _populated_tree(root: Path) -> Path:
    tree = root / "contexts" / "context-a"
    (tree / "venv" / "lib").mkdir(parents=True)
    (tree / "venv" / "lib" / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tree / "venv" / "python").symlink_to("/usr/bin/true")
    return tree


def test_a_discarded_tree_leaves_its_path_and_waits_in_the_discarded_area(
    tmp_path: Path,
) -> None:
    instance_root = tmp_path / "instance"
    tree = _populated_tree(instance_root)

    with InstanceCache.open(instance_root / "cache") as cache:
        key = cache.discard(tree, instance_root=instance_root)
        discarded = cache.area(DISCARDED_AREA).entry(key)

        assert not tree.exists()
        assert (discarded / "venv" / "lib" / "module.py").read_text(
            encoding="utf-8"
        ) == "VALUE = 1\n"


def test_a_discard_left_by_a_stopped_process_is_removed_by_the_next_open(
    tmp_path: Path,
) -> None:
    instance_root = tmp_path / "instance"
    tree = _populated_tree(instance_root)
    neighbour = instance_root / "contexts" / "context-b"
    neighbour.mkdir(parents=True)
    with InstanceCache.open(instance_root / "cache") as cache:
        cache.discard(tree, instance_root=instance_root)
        area = cache.area(DISCARDED_AREA).root

    with InstanceCache.open(instance_root / "cache"):
        assert _names(area) == []
    assert neighbour.is_dir()


def test_a_tree_outside_the_instance_root_is_refused_in_place(tmp_path: Path) -> None:
    instance_root = tmp_path / "instance"
    outside = _populated_tree(tmp_path / "elsewhere")

    with InstanceCache.open(instance_root / "cache") as cache:
        with pytest.raises(ValueError, match=str(outside)):
            cache.discard(outside, instance_root=instance_root)
    assert (outside / "venv" / "lib" / "module.py").is_file()


@pytest.mark.anyio
async def test_the_host_lifetime_reclaimer_deletes_what_was_discarded(
    tmp_path: Path,
) -> None:
    instance_root = tmp_path / "instance"
    tree = _populated_tree(instance_root)

    with InstanceCache.open(instance_root / "cache") as cache:
        trees = TreeDiscard(cache, instance_root=instance_root)
        area = cache.area(DISCARDED_AREA).root
        async with anyio.create_task_group() as host:
            host.start_soon(trees.run)
            trees.discard(tree)
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                while _names(area):
                    await anyio.sleep(0.01)
            host.cancel_scope.cancel()

    assert not tree.exists()


def test_many_holders_of_one_key_share_one_descriptor_until_the_last_exits(
    tmp_path: Path,
) -> None:
    with InstanceCache.open(tmp_path / "cache") as cache:
        area = cache.area(_AREA)
        with ExitStack() as holders:
            for _ in range(64):
                holders.enter_context(area.hold(_KEY, build=_build, verify=_verify))
            assert _lock_descriptors(area.root) == 1
            other = holders.enter_context(
                area.hold("other-key", build=_build, verify=_verify)
            )
            assert _verify(other)
            assert _lock_descriptors(area.root) == 2
        assert _lock_descriptors(area.root) == 0


def test_a_shared_hold_protects_the_entry_until_its_last_holder_exits(
    tmp_path: Path,
) -> None:
    root = tmp_path / "cache"
    with InstanceCache.open(root) as cache:
        area = cache.area(_AREA)
        first = area.hold(_KEY, build=_build, verify=_verify)
        second = area.hold(_KEY, build=_build, verify=_verify)
        entry = first.__enter__()
        second.__enter__()
        first.__exit__(None, None, None)
        with InstanceCache.open(root):
            assert _verify(entry)
        (entry / "value").write_text("tampered", encoding="utf-8")
        with pytest.raises(CacheEntryCorrupt):
            with area.hold(_KEY, build=_build, verify=_verify):
                pass
        second.__exit__(None, None, None)
        with InstanceCache.open(root):
            reclaimed = _names(area.root)
    assert reclaimed == []


def test_overlapping_holds_across_threads_share_the_key_safely(
    tmp_path: Path,
) -> None:
    builds: list[int] = []

    def build(target: Path) -> None:
        builds.append(1)
        _build(target)

    errors: list[BaseException] = []
    with InstanceCache.open(tmp_path / "cache") as cache:
        area = cache.area(_AREA)
        start = threading.Barrier(16)

        def work() -> None:
            try:
                start.wait()
                for _ in range(20):
                    with area.hold(_KEY, build=build, verify=_verify) as entry:
                        assert _verify(entry)
                        with area.hold(_KEY, build=build, verify=_verify):
                            assert _lock_descriptors(area.root) == 1
            except BaseException as error:
                errors.append(error)

        threads = [threading.Thread(target=work) for _ in range(16)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert errors == []
        assert builds == [1]
        assert _lock_descriptors(area.root) == 0
