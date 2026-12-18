from __future__ import annotations

import pytest
from perdura.primitive.object_identity import (
    ObjectKind,
    allocate_object_id,
    is_short_object_id,
    is_valid_object_id,
    new_object_id,
)


@pytest.mark.parametrize("kind", list(ObjectKind))
def test_new_ids_are_prefixed_twelve_character_base32(kind: ObjectKind) -> None:
    identity = new_object_id(kind)

    assert is_short_object_id(identity, kind)
    assert identity.startswith(f"{kind.value}_")
    assert len(identity) == 14


def test_kind_prefixes_are_distinct() -> None:
    prefixes = [kind.value for kind in ObjectKind]

    assert len(set(prefixes)) == len(prefixes) == 9


def test_stored_long_identifiers_still_validate() -> None:
    long_identity = "0123456789abcdef0123456789abcdef"  # pragma: allowlist secret

    assert is_valid_object_id(long_identity)
    assert is_valid_object_id(new_object_id(ObjectKind.WORK_ITEM))
    assert not is_short_object_id(long_identity)
    assert not is_valid_object_id("")


def test_forced_collision_regenerates_without_overwriting() -> None:
    stored: set[str] = set()
    first = allocate_object_id(ObjectKind.CHANNEL, stored.__contains__)
    stored.add(first)
    probes: list[str] = []

    def is_taken(candidate: str) -> bool:
        probes.append(candidate)
        return candidate in stored or len(probes) <= 2

    second = allocate_object_id(ObjectKind.CHANNEL, is_taken)

    assert len(probes) == 3
    assert second not in stored
    assert is_short_object_id(second, ObjectKind.CHANNEL)


def test_exhausted_retries_fail_instead_of_reusing_an_identifier() -> None:
    with pytest.raises(RuntimeError):
        allocate_object_id(ObjectKind.FILE, lambda _candidate: True)
