"""Which Host folders a workspace may use."""

from pathlib import Path

import pytest
from perdura.app.workspace_folder import (
    WorkspaceFolderPolicy,
    WorkspaceFolderRefusal,
    WorkspaceFolderRefused,
)


def _policy(tmp_path: Path) -> WorkspaceFolderPolicy:
    home = tmp_path / "home"
    for hidden in (".ssh", ".config/gh", ".kube"):
        (home / hidden).mkdir(parents=True)
    (home / "projects" / "site").mkdir(parents=True)
    instance = home / ".perdura"
    (instance / "contexts").mkdir(parents=True)
    cache = tmp_path / "task-cache"
    cache.mkdir()
    return WorkspaceFolderPolicy(
        instance_root=instance,
        protected_storage_roots=lambda: (instance / "contexts", cache),
        host_home=home,
    )


def _refusal(policy: WorkspaceFolderPolicy, path: Path | str) -> WorkspaceFolderRefusal:
    with pytest.raises(WorkspaceFolderRefused) as refused:
        policy.admit(str(path))
    return refused.value.reason


@pytest.mark.parametrize("relative", ["home/projects/site", "outside"])
def test_an_ordinary_folder_is_admitted_resolved(tmp_path: Path, relative: str) -> None:
    policy = _policy(tmp_path)
    folder = tmp_path / relative
    folder.mkdir(parents=True, exist_ok=True)

    assert policy.admit(str(folder)) == folder.resolve()


@pytest.mark.parametrize(
    ("relative", "reason"),
    [
        ("home", WorkspaceFolderRefusal.INSTANCE),
        ("home/.ssh", WorkspaceFolderRefusal.HOST_CONFIGURATION),
        ("home/.config", WorkspaceFolderRefusal.HOST_CONFIGURATION),
        ("home/.config/gh", WorkspaceFolderRefusal.HOST_CONFIGURATION),
        ("home/.kube", WorkspaceFolderRefusal.HOST_CONFIGURATION),
        ("home/.perdura", WorkspaceFolderRefusal.INSTANCE),
        ("home/.perdura/contexts", WorkspaceFolderRefusal.INSTANCE),
        ("task-cache", WorkspaceFolderRefusal.PROTECTED_STORAGE),
        ("absent", WorkspaceFolderRefusal.MISSING),
    ],
)
def test_a_guarded_location_is_refused(
    tmp_path: Path, relative: str, reason: WorkspaceFolderRefusal
) -> None:
    assert _refusal(_policy(tmp_path), tmp_path / relative) is reason


def test_a_folder_containing_the_instance_is_refused(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    policy = WorkspaceFolderPolicy(
        instance_root=tmp_path / "home" / "projects" / "site" / "instance",
        protected_storage_roots=tuple,
        host_home=policy.host_home,
    )

    assert (
        _refusal(policy, tmp_path / "home" / "projects")
        is WorkspaceFolderRefusal.INSTANCE
    )


@pytest.mark.parametrize("path", ["/", "/usr/local/lib", "/etc", "/System/Library"])
def test_a_system_directory_is_refused(tmp_path: Path, path: str) -> None:
    if not Path(path).is_dir():
        pytest.skip(f"{path} is not a directory on this Host")
    assert _refusal(_policy(tmp_path), path) is WorkspaceFolderRefusal.SYSTEM


def test_a_link_is_judged_by_where_it_leads(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    link = tmp_path / "home" / "projects" / "keys"
    link.symlink_to(tmp_path / "home" / ".ssh")

    assert _refusal(policy, link) is WorkspaceFolderRefusal.HOST_CONFIGURATION


def test_the_home_itself_is_refused_when_nothing_else_holds_it(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    policy = WorkspaceFolderPolicy(
        instance_root=tmp_path / "instance",
        protected_storage_roots=tuple,
        host_home=home,
    )

    assert _refusal(policy, home) is WorkspaceFolderRefusal.HOST_CONFIGURATION


def test_a_file_or_a_relative_path_is_refused(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    file = tmp_path / "home" / "projects" / "notes.txt"
    file.write_text("x")

    assert _refusal(policy, file) is WorkspaceFolderRefusal.NOT_DIRECTORY
    assert _refusal(policy, "projects/site") is WorkspaceFolderRefusal.NOT_ABSOLUTE
