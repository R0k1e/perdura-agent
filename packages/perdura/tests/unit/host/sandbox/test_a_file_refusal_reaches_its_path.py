"""Portable compiled geometry checks; native OS effects live beside these tests."""

from pathlib import Path

from perdura.abi.execution.sandbox import (
    SandboxFileBoundary,
    SandboxFileRange,
    SandboxProfile,
    sandbox_profile_allows,
)
from perdura.abi.plugin.capability import AccessScope
from perdura.abi.plugin.permission import FilesystemObjectExtent


def _allows(profile: SandboxProfile, path: Path, operation: str = "read") -> bool:
    return sandbox_profile_allows(
        profile, scope=AccessScope.FILE, op=operation, selectors={"path": str(path)}
    )


def _profile(root: Path, *boundaries: SandboxFileBoundary) -> SandboxProfile:
    return SandboxProfile(
        profile_id="compiled-test",
        file_read_roots=(str(root),),
        file_write_roots=(str(root),),
        file_refusals=boundaries,
    )


def test_a_directory_refusal_reaches_its_contents_and_no_sibling(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    private = root / ".ssh"
    profile = _profile(
        root,
        SandboxFileBoundary(path=str(private), extent=FilesystemObjectExtent.DIRECTORY),
    )
    assert not _allows(profile, private)
    assert not _allows(profile, private / "id_x")
    assert _allows(profile, root / ".sshx")


def test_an_exact_refusal_does_not_turn_into_a_directory_range(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    target = root / "credential"
    profile = _profile(
        root, SandboxFileBoundary(path=str(target), extent=FilesystemObjectExtent.EXACT)
    )
    assert not _allows(profile, target)
    assert _allows(profile, root / "credential-copy")
    assert _allows(profile, target / "another-range")


def test_a_compiled_distinct_source_hole_preserves_an_independent_inner_refusal(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    instance = root / "instance"
    workspace = instance / "contexts" / "own"
    private = workspace / "private"
    profile = _profile(
        root,
        SandboxFileBoundary(
            path=str(instance),
            extent=FilesystemObjectExtent.DIRECTORY,
            excluded_ranges=(
                SandboxFileRange(
                    path=str(workspace), extent=FilesystemObjectExtent.DIRECTORY
                ),
            ),
        ),
        SandboxFileBoundary(path=str(private), extent=FilesystemObjectExtent.DIRECTORY),
    )
    for operation in ("read", "write", "list", "delete"):
        assert _allows(profile, workspace / "note.md", operation)
        assert not _allows(profile, private / "key", operation)
        assert not _allows(
            profile, instance / "contexts" / "other" / "note.md", operation
        )


def test_a_scoped_grant_does_not_exempt_a_none_boundary(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    instance = root / "instance"
    own = instance / "own"
    profile = _profile(
        root,
        SandboxFileBoundary(
            path=str(instance), extent=FilesystemObjectExtent.DIRECTORY
        ),
    )
    profile = profile.model_copy(
        update={
            "file_scoped_roots": (str(instance),),
            "file_scoped_grants": (str(own),),
        }
    )
    assert not _allows(profile, own / "note.md")
    assert not _allows(profile, own / "note.md", "write")


def test_a_hard_exclusion_still_refuses_an_explicit_compiled_hole(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    vault = root / "vault"
    exposed = vault / "exposed"
    profile = _profile(
        root,
        SandboxFileBoundary(
            path=str(vault),
            extent=FilesystemObjectExtent.DIRECTORY,
            excluded_ranges=(
                SandboxFileRange(
                    path=str(exposed), extent=FilesystemObjectExtent.DIRECTORY
                ),
            ),
        ),
    )
    profile = profile.model_copy(update={"file_excluded_roots": (str(exposed),)})
    assert not _allows(profile, exposed / "key")
    assert not _allows(profile, exposed / "key", "write")
    assert _allows(profile, root / "other")


def test_a_missing_refusal_does_not_hide_its_parent_or_a_sibling(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    missing = root / "future-private"
    profile = _profile(
        root,
        SandboxFileBoundary(path=str(missing), extent=FilesystemObjectExtent.DIRECTORY),
    )
    assert _allows(profile, root)
    assert _allows(profile, root / "future-private-sibling")
    assert not _allows(profile, missing / "future-key")
