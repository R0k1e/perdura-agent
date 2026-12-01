import pytest
from perdura.abi.json import JsonObject
from perdura.abi.notice.json_migration import (
    JsonMigrationChain,
    JsonMigrationStep,
)
from perdura.primitive.identities import SchemaVersion


def _one_to_two(payload: JsonObject) -> JsonObject:
    return {
        **payload,
        "schema_version": 2,
        "new_name": payload["old_name"],
    }


def test_json_migration_chain_applies_every_adjacent_step() -> None:
    chain = JsonMigrationChain(
        owner="test.record",
        baseline=SchemaVersion(1),
        current=SchemaVersion(2),
        steps=(
            JsonMigrationStep(
                from_version=SchemaVersion(1),
                to_version=SchemaVersion(2),
                removes=frozenset(),
                introduces=frozenset(),
                migrate=_one_to_two,
            ),
        ),
    )

    migrated = chain.migrate({"schema_version": 1, "old_name": "value"})

    assert migrated == {
        "schema_version": 2,
        "old_name": "value",
        "new_name": "value",
    }


def test_json_migration_chain_rejects_a_missing_adjacent_step() -> None:
    with pytest.raises(ValueError, match="incomplete baseline-to-current chain"):
        JsonMigrationChain(
            owner="test.record",
            baseline=SchemaVersion(1),
            current=SchemaVersion(2),
            steps=(),
        )


def _describe_legacy_loss(payload: JsonObject) -> tuple[str, ...]:
    legacy = payload.get("legacy")
    if legacy is None:
        return ()
    return (f"dropped legacy={legacy!r}",)


def _external_version_chain() -> JsonMigrationChain:
    return JsonMigrationChain(
        owner="test.external",
        version_field=None,
        baseline=SchemaVersion(1),
        current=SchemaVersion(2),
        steps=(
            JsonMigrationStep(
                from_version=SchemaVersion(1),
                to_version=SchemaVersion(2),
                removes=frozenset({("legacy",)}),
                introduces=frozenset(),
                describe_loss=_describe_legacy_loss,
            ),
        ),
    )


def test_external_version_chain_migrates_from_a_supplied_version() -> None:
    outcome = _external_version_chain().migrate_from(
        {"legacy": None, "name": "value"},
        from_version=SchemaVersion(1),
    )

    assert outcome.payload == {"name": "value"}
    assert outcome.losses == ()


def test_external_version_chain_reports_what_it_could_not_carry_forward() -> None:
    outcome = _external_version_chain().migrate_from(
        {"legacy": "subscription-7", "name": "value"},
        from_version=SchemaVersion(1),
    )

    assert outcome.payload == {"name": "value"}
    assert outcome.losses == ("dropped legacy='subscription-7'",)


def test_a_payload_already_at_current_version_is_returned_unchanged() -> None:
    outcome = _external_version_chain().migrate_from(
        {"name": "value"},
        from_version=SchemaVersion(2),
    )

    assert outcome.payload == {"name": "value"}
    assert outcome.losses == ()


def test_migrate_from_rejects_a_version_ahead_of_current() -> None:
    with pytest.raises(ValueError, match="outside the retained chain"):
        _external_version_chain().migrate_from(
            {"name": "value"},
            from_version=SchemaVersion(3),
        )


def test_migrate_requires_an_in_payload_version_field() -> None:
    with pytest.raises(ValueError, match="use migrate_from"):
        _external_version_chain().migrate({"name": "value"})


def test_migration_is_idempotent_across_repeated_upgrades() -> None:
    chain = _external_version_chain()
    source: JsonObject = {"legacy": "subscription-7", "name": "value"}

    first = chain.migrate_from(source, from_version=SchemaVersion(1))
    second = chain.migrate_from(first.payload, from_version=SchemaVersion(2))

    assert first.payload == second.payload
    assert source == {"legacy": "subscription-7", "name": "value"}
