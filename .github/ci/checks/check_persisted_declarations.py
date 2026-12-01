"""Check the current tree's persisted declarations and test fixtures."""

from perdura.infra.persistence.contract_catalog import (
    validate_current_formats,
    validate_message_migration_fixture_coverage,
    validate_persisted_structures,
    validate_persisted_write_boundaries,
    validate_retained_fixtures,
)


def main() -> int:
    validate_current_formats()
    errors = (
        *validate_persisted_write_boundaries(),
        *validate_retained_fixtures(),
        *validate_persisted_structures(),
        *validate_message_migration_fixture_coverage(),
    )
    for error in errors:
        print(error)
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
