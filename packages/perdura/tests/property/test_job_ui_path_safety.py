"""Property test: dashboard static-asset path resolution never escapes its root.

Covers spec invariant `static_path_confined` / scenario
`static_path_traversal_blocked`: for any client-supplied path, the resolver
either rejects it or returns a real file confined to the root — it never
resolves to anything outside the root (e.g. shared/.git, sibling files).
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from hypothesis import given
from hypothesis import strategies as st
from perdura.infra.persistence.fs.path_guard import (
    ConfinedAssetError,
    resolve_confined_asset,
)

_ROOT = Path(tempfile.mkdtemp()) / "dashboard"
_ROOT.mkdir(parents=True, exist_ok=True)
(_ROOT / "index.html").write_text("<h1>ok</h1>", encoding="utf-8")
# A sibling secret outside the root that must never be reachable.
(_ROOT.parent / "secret.txt").write_text("secret", encoding="utf-8")


@given(file_path=st.text())
def test_resolve_confined_never_escapes_root(file_path: str) -> None:
    try:
        result = resolve_confined_asset(_ROOT, file_path)
    except ConfinedAssetError:
        return  # rejection is an acceptable outcome
    # If it returned a path, it must be a real file inside the root.
    assert result.resolve().is_relative_to(_ROOT.resolve())
    assert result.is_file()


@given(
    file_path=st.sampled_from(
        [
            "../secret.txt",
            "a/../../secret.txt",
            "/etc/passwd",
            "..\\secret.txt",
            "./../secret.txt",
            "subdir/../../secret.txt",
        ]
    )
)
def test_known_traversals_are_blocked(file_path: str) -> None:
    try:
        result = resolve_confined_asset(_ROOT, file_path)
    except ConfinedAssetError:
        return
    assert result.resolve().is_relative_to(_ROOT.resolve())


def test_resolve_confined_serves_real_file() -> None:
    result = resolve_confined_asset(_ROOT, "index.html")
    assert result == (_ROOT / "index.html").resolve()
