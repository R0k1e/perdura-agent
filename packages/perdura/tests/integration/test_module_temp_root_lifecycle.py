from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

_CREATED_ROOTS: list[Path] = []


@pytest.fixture(scope="module")
def module_root_probe(module_temp_root: Path) -> Iterator[Path]:
    _CREATED_ROOTS.append(module_temp_root)
    marker = module_temp_root / "marker.txt"
    marker.write_text("module scratch", encoding="utf-8")
    yield module_temp_root


@pytest.fixture(scope="session", autouse=True)
def verify_module_roots_are_removed() -> Iterator[None]:
    yield
    remaining = tuple(root for root in _CREATED_ROOTS if root.exists())
    if remaining:
        pytest.fail(
            "location=verify_module_roots_are_removed "
            "cause=module scratch survived fixture teardown "
            f"context=remaining={remaining!r} expected=empty"
        )


def test_module_temp_root_is_removed_after_module_teardown(
    module_root_probe: Path,
) -> None:
    assert module_root_probe.joinpath("marker.txt").read_text(encoding="utf-8") == (
        "module scratch"
    )


pytestmark = pytest.mark.contract_family("runtime.host")
