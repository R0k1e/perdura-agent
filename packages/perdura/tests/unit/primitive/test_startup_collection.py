"""A startup pause defers cyclic collection until its last holder releases it."""

import gc
from collections.abc import Iterator

import pytest
from perdura.primitive.startup_collection import (
    CollectionPause,
    hold_process_startup,
    release_process_startup,
    settle_process_startup,
)


@pytest.fixture(autouse=True)
def restore_collection() -> Iterator[None]:
    release_process_startup()
    enabled = gc.isenabled()
    frozen = gc.get_freeze_count()
    yield
    release_process_startup()
    if gc.get_freeze_count() > frozen:
        gc.unfreeze()
    if enabled:
        gc.enable()
    else:
        gc.disable()


def test_collection_resumes_only_when_the_last_holder_releases() -> None:
    gc.enable()
    first = CollectionPause()
    second = CollectionPause()
    assert not gc.isenabled()

    first.resume()
    first.resume()
    assert not gc.isenabled()

    second.resume()
    assert gc.isenabled()


def test_a_pause_never_enables_collection_the_process_had_disabled() -> None:
    gc.disable()
    with CollectionPause():
        assert not gc.isenabled()
    assert not gc.isenabled()


def test_the_process_startup_pause_is_held_once_and_released_by_either_end() -> None:
    gc.enable()
    hold_process_startup()
    hold_process_startup()
    assert not gc.isenabled()

    release_process_startup()
    assert gc.isenabled()
    release_process_startup()
    assert gc.isenabled()


def test_settling_keeps_startup_objects_out_of_later_collections() -> None:
    gc.enable()
    hold_process_startup()
    frozen_before = gc.get_freeze_count()

    settle_process_startup()

    assert gc.isenabled()
    assert gc.get_freeze_count() > frozen_before


def test_settling_a_process_that_holds_no_pause_changes_nothing() -> None:
    gc.enable()
    frozen_before = gc.get_freeze_count()

    settle_process_startup()

    assert gc.isenabled()
    assert gc.get_freeze_count() == frozen_before
