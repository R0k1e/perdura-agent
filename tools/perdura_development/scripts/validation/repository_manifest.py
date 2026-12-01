"""The delivery branch the repository declares for the delivery scripts.

A maintainer checkout binds its delivery branch in `signetum.toml
[delivery].branch`; the public tree carries no such file and delivers to
main. Every delivery and validation script reads the branch here. A leaf: it
imports only the standard library.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

DELIVERY_REMOTE = "origin"
PUBLIC_DELIVERY_BRANCH = "main"
MANIFEST_PATH = Path(__file__).resolve().parents[4] / "signetum.toml"


def _declared_delivery_branch() -> str:
    if not MANIFEST_PATH.is_file():
        return f"{DELIVERY_REMOTE}/{PUBLIC_DELIVERY_BRANCH}"
    with MANIFEST_PATH.open("rb") as handle:
        manifest = tomllib.load(handle)
    branch = manifest.get("delivery", {}).get("branch")
    if not isinstance(branch, str) or not branch:
        raise ValueError(
            f"[repository_manifest] [delivery].branch must name one branch: "
            f"path={MANIFEST_PATH} value={branch!r}"
        )
    return f"{DELIVERY_REMOTE}/{branch}"


DELIVERY_BRANCH = _declared_delivery_branch()
