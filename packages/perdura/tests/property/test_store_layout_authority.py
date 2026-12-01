from __future__ import annotations

from pathlib import Path

from hypothesis import given
from hypothesis import strategies as st
from perdura.infra.persistence.instance import store_layout

_SAFE_SEGMENTS = st.from_regex(r"[A-Za-z0-9][A-Za-z0-9._-]{0,15}", fullmatch=True)
_ROOTS = st.lists(_SAFE_SEGMENTS, min_size=1, max_size=4).map(
    lambda parts: Path(*parts)
)


@given(root=_ROOTS)
def test_message_log_path_is_db_domain_db(root: Path) -> None:
    assert store_layout.store_message_log_path(root) == root / "db" / "domain.db"


@given(root=_ROOTS)
def test_provisioning_path_is_db_domain_db_provisioning(root: Path) -> None:
    expected = root / "db" / "domain.db.provisioning"
    assert store_layout.store_provisioning_path(root) == expected


@given(root=_ROOTS)
def test_db_dir_is_parent_of_both_and_named_db(root: Path) -> None:
    db_dir = store_layout.store_db_dir(root)
    assert db_dir.name == "db"
    assert store_layout.store_message_log_path(root).parent == db_dir
    assert store_layout.store_provisioning_path(root).parent == db_dir


@given(instance_root=_ROOTS)
def test_instance_log_path_is_private_db_domain_db(instance_root: Path) -> None:
    expected = instance_root / "_instance" / "db" / "domain.db"
    assert store_layout.instance_message_log_path(instance_root) == expected


@given(instance_root=_ROOTS)
def test_instance_subtrees_sit_under_private_root(instance_root: Path) -> None:
    private = store_layout.instance_private_root(instance_root)
    assert private.name == "_instance"
    assert store_layout.instance_resources_root(instance_root) == private / "resources"
    assert store_layout.instance_cache_root(instance_root) == private / "cache"


def test_domain_database_names_are_the_sole_authority() -> None:
    assert store_layout.DOMAIN_DATABASE_NAMES == frozenset(
        {"domain.db", "domain.db.provisioning"}
    )


@given(root=_ROOTS)
def test_helpers_preserve_relative_roots_without_resolving(root: Path) -> None:
    # Helpers append verbatim; a relative root stays relative (no .resolve()).
    log_path = store_layout.store_message_log_path(root)
    assert not log_path.is_absolute() or root.is_absolute()
    assert log_path == root / "db" / "domain.db"
