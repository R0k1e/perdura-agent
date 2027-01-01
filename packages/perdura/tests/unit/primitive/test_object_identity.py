from __future__ import annotations

import pytest
from perdura.primitive.hash import sha256_hex
from perdura.primitive.object_identity import (
    ObjectKind,
    is_short_object_id,
    is_valid_object_id,
    new_object_id,
    resolve_digest_identity,
    short_id_from_digest,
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
    long_identity = sha256_hex("stored before the upgrade")

    assert is_valid_object_id(long_identity)
    assert is_valid_object_id(new_object_id(ObjectKind.WORK_ITEM))
    assert not is_short_object_id(long_identity)
    assert not is_valid_object_id("")


def test_digest_identity_is_short_and_stable() -> None:
    digest = sha256_hex("one intent")

    first = short_id_from_digest(ObjectKind.WORK_ITEM, digest)

    assert first == short_id_from_digest(ObjectKind.WORK_ITEM, digest)
    assert is_short_object_id(first, ObjectKind.WORK_ITEM)
    assert len(first) == 14
    assert short_id_from_digest(ObjectKind.WORK_ITEM, digest, 13).startswith(first)


def test_retry_with_the_same_digest_resolves_to_the_stored_identity() -> None:
    digest = sha256_hex("retried intent")
    stored = short_id_from_digest(ObjectKind.CHANNEL, digest)

    identity = resolve_digest_identity(
        ObjectKind.CHANNEL,
        digest,
        existing=stored,
        held_by_other=lambda _candidate: True,
    )

    assert identity == stored


def test_forced_prefix_collision_extends_deterministically() -> None:
    digest = sha256_hex("second intent")
    base = short_id_from_digest(ObjectKind.CHANNEL, digest)

    identity = resolve_digest_identity(
        ObjectKind.CHANNEL,
        digest,
        existing=None,
        held_by_other=lambda candidate: candidate == base,
    )

    assert identity == short_id_from_digest(ObjectKind.CHANNEL, digest, 13)
    assert identity.startswith(base)


def test_identity_minted_in_the_long_form_is_returned_not_duplicated() -> None:
    digest = sha256_hex("pre-upgrade intent")

    identity = resolve_digest_identity(
        ObjectKind.AGENT,
        digest,
        existing=digest,
        held_by_other=lambda _candidate: False,
    )

    assert identity == digest
