"""Shared filesystem vocabulary for native Context and Run capabilities.

Concrete owner roots belong to the host layout authority. This module names
subtrees used by both Plugin producers and runtime consumers; callers provide
the exact authorized Context or Run root.
"""

from collections.abc import Callable
from enum import StrEnum
from pathlib import Path, PurePosixPath

PERDURA_ROOT_RELATIVE = ".perdura"
SHARED_ROOT_RELATIVE = "shared"

# The Context-runtime upper of the copy-on-write view presented at the Host home
# path. It is process state, never a package registry or a second workspace.
PROCESS_HOME_DIRECTORY = "process-home"
PLUGINS_ROOT_RELATIVE = f"{PERDURA_ROOT_RELATIVE}/plugins"
PRIVATE_ATTACHMENTS_ROOT_RELATIVE = "attachments"
# Files the Host fetched for the Agent (web downloads, email attachments), below
# the Task-private root: the Agent-facing `me.agentdir/downloads/`.
PRIVATE_DOWNLOADS_ROOT_RELATIVE = "downloads"


def staged_download_name(filename: str, identifier: str) -> str:
    """The hidden name a fetched file has until all of it is written."""

    return f".{filename}.{identifier}.part"


PRIVATE_PLUGINS_ROOT_RELATIVE = "plugins"
# A Run's copy of each Skill's references, scripts and assets, below the
# Agent directory at skills/<package>/<skill>/. It is not the draft root above,
# so checking out a package never meets its own Run copy.
PRIVATE_SKILLS_ROOT_RELATIVE = "skills"
PRIVATE_PACKAGES_ROOT_RELATIVE = "packages"
PRIVATE_SETUP_ROOT_RELATIVE = "setup"

# Directories the runtime owns below a Task's runtime artifact root, which sits
# outside the workdir rather than under a `.perdura` root. They are named here for
# the same reason as everything above: a Plugin that reads a runtime artifact
# and the runtime that writes it must derive the path from one constant, and
# this module is where that knowledge lives. Being outside the workdir changes
# where the root comes from, not who names what hangs beneath it.
RUNTIME_ARTIFACT_COPIES_DIRECTORY = "artifact_copies"
RUNTIME_MEDIA_INPUTS_DIRECTORY = "media-inputs"
RUNTIME_MEDIA_PRESENTATIONS_DIRECTORY = "media-presentations"

# Memory is owned by an explicitly authorized source Context. The host selects
# its root; both the provider and materializer use this shared subtree name.
MEMORY_ROOT_RELATIVE = "memory"

# Instruction overlay filename, read from authorized Context and Run views at
# prompt assembly rather than copied into another instruction authority.
AGENT_INSTRUCTIONS_FILENAME = "AGENTS.md"


class FileAccess(StrEnum):
    """The explicit filesystem authority for a filesystem path."""

    READ_ONLY = "read_only"
    READ_WRITE = "read_write"


def attachment_basename(name: str) -> str:
    """Single authority for reducing an attachment filename to a safe basename.

    Strips any directory component and rejects empty/traversal names, so a
    caller-supplied filename can never introduce a path separator or escape the
    attachments root. Used by the upload authority (the stored attachment name),
    the communication projection (the displayed name), and the runtime
    materializer (the on-disk name) so all three agree.
    """

    base = PurePosixPath(name.replace("\\", "/")).name
    if not base or base in {".", ".."}:
        return "attachment"
    return base


def attachment_relative_path(resource_id: str, name: str) -> str:
    """Location-independent path of one task attachment below a private root.

    Single authority for ``attachments/<resource_id>/<basename>``. It needs
    only the stored attachment, so a projection of a stored Message states it
    wherever that Message is read, with or without a Task filesystem; the
    absolute capability path is this suffix joined onto the Task-private root.
    ``name`` is reduced to a basename so the path stays confined to the
    attachments root.
    """

    if (
        not resource_id
        or "/" in resource_id
        or "\\" in resource_id
        or resource_id in (".", "..")
    ):
        # `.` and `..` are the two POSIX path components pathlib collapses
        # (or reinterprets) rather than keeps as a literal segment: joining
        # either onto the attachments root silently drops one path part, and
        # `..` would escape the attachments root.
        raise ValueError(
            "attachment_relative_path: resource_id must be a non-empty opaque id, "
            f"not a path component; resource_id={resource_id!r}"
        )
    return (
        f"{PRIVATE_ATTACHMENTS_ROOT_RELATIVE}/{resource_id}/{attachment_basename(name)}"
    )


def attachment_absolute_path(private_root: Path, resource_id: str, name: str) -> Path:
    """Absolute capability path for one materialized task attachment.

    The runtime materializer writes here and every Agent-facing rendering
    names it: ``attachment_relative_path`` joined onto the Task-private root.
    """

    return private_root.resolve() / attachment_relative_path(resource_id, name)


def runtime_media_presentations_root(runtime_artifacts_root: Path) -> Path:
    """Return the private root for provider-specific media transformations."""

    return runtime_artifacts_root / RUNTIME_MEDIA_PRESENTATIONS_DIRECTORY


def runtime_environment_root(runtime_root: Path) -> Path:
    """Return the Task Python virtual environment root beneath a runtime root."""

    return runtime_root / ".venv"


def writable_media_inputs_root(
    media_inputs_root: Path, *, is_symlink: Callable[[Path], bool]
) -> Path:
    """The media inputs directory, which the sandbox itself writes."""
    if is_symlink(media_inputs_root):
        raise ValueError(
            "Sandbox writable artifact root cannot be a symbolic link; "
            f"path={str(media_inputs_root)!r}"
        )
    return media_inputs_root


__all__ = [
    "AGENT_INSTRUCTIONS_FILENAME",
    "MEMORY_ROOT_RELATIVE",
    "PERDURA_ROOT_RELATIVE",
    "PLUGINS_ROOT_RELATIVE",
    "PRIVATE_ATTACHMENTS_ROOT_RELATIVE",
    "PRIVATE_DOWNLOADS_ROOT_RELATIVE",
    "PRIVATE_PACKAGES_ROOT_RELATIVE",
    "PRIVATE_PLUGINS_ROOT_RELATIVE",
    "PRIVATE_SETUP_ROOT_RELATIVE",
    "PRIVATE_SKILLS_ROOT_RELATIVE",
    "PROCESS_HOME_DIRECTORY",
    "RUNTIME_ARTIFACT_COPIES_DIRECTORY",
    "RUNTIME_MEDIA_INPUTS_DIRECTORY",
    "RUNTIME_MEDIA_PRESENTATIONS_DIRECTORY",
    "SHARED_ROOT_RELATIVE",
    "FileAccess",
    "attachment_absolute_path",
    "attachment_basename",
    "attachment_relative_path",
    "runtime_environment_root",
    "runtime_media_presentations_root",
    "staged_download_name",
    "writable_media_inputs_root",
]
