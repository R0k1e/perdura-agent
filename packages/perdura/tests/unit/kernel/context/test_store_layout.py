"""Opaque logical identities never become untrusted filesystem segments."""

from __future__ import annotations

from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.infra.persistence.context.layout import (
    context_media_inputs_root,
    context_runtime_artifacts_root,
    context_runtime_root,
    context_store_path,
    is_context_store_directory,
    runtime_environment_root,
    sandbox_boot_path,
    sandbox_boot_root,
    sandbox_patch_config_path,
    sandbox_profile_path,
)
from perdura.primitive.identities import ContextId

_SAFE_IDENTITIES = st.from_regex(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}", fullmatch=True)
_OPAQUE_IDENTITIES = st.one_of(
    _SAFE_IDENTITIES,
    _SAFE_IDENTITIES.map(lambda value: f"../{value}"),
    _SAFE_IDENTITIES.map(lambda value: f"/{value}"),
    _SAFE_IDENTITIES.map(lambda value: f"{value}/../other"),
    _SAFE_IDENTITIES.map(lambda value: f"{value}/child"),
    st.tuples(
        st.text(max_size=16),
        st.sampled_from(("/", "\\")),
        st.text(max_size=16),
    ).map(lambda parts: "".join(parts)),
)


@given(identity=_OPAQUE_IDENTITIES)
def test_generated_context_identities_stay_in_their_owner_roots(
    identity: str,
) -> None:
    root = Path("context-layout-property-root").resolve()
    context_id = ContextId(identity)
    store = context_store_path(root, context_id)
    media = context_media_inputs_root(root, context_id)
    runtime = context_runtime_root(root, context_id)

    assert is_context_store_directory(root, store.parent)
    assert store.name == "domain.db"
    assert store.resolve().is_relative_to(root)
    assert media.parent == store.parent
    assert runtime.resolve().is_relative_to(root)


def test_context_layout_confines_opaque_identities(tmp_path: Path) -> None:
    identities = ("ordinary", "../outside", "/absolute", "a/b", "a\\b", "CON", "研究")
    stores = tuple(
        context_store_path(tmp_path, ContextId(value)) for value in identities
    )
    runtimes = tuple(
        context_runtime_root(tmp_path, ContextId(value)) for value in identities
    )
    assert len(frozenset(stores)) == len(identities)
    assert len(frozenset(runtimes)) == len(identities)
    assert all(path.is_relative_to(tmp_path) for path in (*stores, *runtimes))
    assert all(len(path.parent.name) == 64 for path in stores)


def test_context_runtime_files_use_the_same_native_roots(tmp_path):
    owner = ContextId("研究")
    runtime = context_runtime_root(tmp_path, owner)
    artifacts = context_runtime_artifacts_root(tmp_path, owner)
    boot = sandbox_boot_root(artifacts, "runtime-identity")
    assert runtime_environment_root(runtime) == runtime / ".venv"
    assert artifacts == runtime / "artifacts"
    assert (
        sandbox_boot_path(artifacts, "runtime-identity") == boot / "sandbox-boot.json"
    )
    assert (
        sandbox_profile_path(artifacts, "runtime-identity")
        == boot / "sandbox-profile.txt"
    )
    assert (
        sandbox_patch_config_path(artifacts, "runtime-identity")
        == boot / "patch-config.json"
    )
    assert boot.is_relative_to(runtime)


@pytest.mark.parametrize("identity", ["", ".", "..", "a/b", "a\\b", "\x00"])
def test_boot_identity_cannot_escape_its_admitted_runtime(tmp_path, identity):
    with pytest.raises(ValueError):
        sandbox_boot_root(tmp_path, identity)
