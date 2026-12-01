"""Prepare configured hooks explicitly, then run their sealed descriptions offline.

The pinned pre-commit library owns hook resolution, filtering and execution.
Only prepare_hooks may instantiate its Store or resolve repositories.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import subprocess
import sys
from pathlib import Path

from pre_commit.clientlib import load_config
from pre_commit.commands.run import Classifier, _get_diff, _run_single_hook
from pre_commit.hook import Hook
from pre_commit.prefix import Prefix
from pre_commit.repository import _hook_installed, all_hooks, install_hook_envs
from pre_commit.store import Store

if __package__:
    from validation.local_launch_contract import LaunchEffect, local_launch_effect
    from validation.prepared_environment import (
        PreparationMissing,
        dependency_identity,
        preparation_root,
    )
else:
    from local_launch_contract import LaunchEffect, local_launch_effect
    from prepared_environment import (
        PreparationMissing,
        dependency_identity,
        preparation_root,
    )

_PREPARE = "mise exec -- just prepare"
_SEQUENCE_FIELDS = frozenset(
    {
        "types",
        "types_or",
        "exclude_types",
        "additional_dependencies",
        "args",
        "stages",
    }
)
_BOOLEAN_FIELDS = frozenset(
    {
        "always_run",
        "fail_fast",
        "pass_filenames",
        "require_serial",
        "verbose",
    }
)


def _identity(root: Path) -> str:
    digest = hashlib.sha256(dependency_identity(root).encode())
    digest.update(importlib.metadata.version("pre_commit").encode())
    digest.update(Path(__file__).read_bytes())
    return digest.hexdigest()


def _artifact(root: Path) -> Path:
    return preparation_root(root) / "hooks" / _identity(root)


def prepare_hooks(root: Path) -> None:
    """Resolve and install every configured hook as an explicit prepare action."""
    root = root.resolve()
    artifact = _artifact(root)
    artifact.mkdir(parents=True, exist_ok=True)
    previous = Path.cwd()
    try:
        os.chdir(root)
        config = load_config(str(root / ".pre-commit-config.yaml"))
        hooks = all_hooks(config, Store(str(artifact / "store")))
        install_hook_envs(hooks, Store(str(artifact / "store")))
        payload = {
            "identity": _identity(root),
            "files": config["files"],
            "exclude": config["exclude"],
            "hooks": [
                {
                    **hook._asdict(),
                    "prefix": hook.prefix.prefix_dir,
                    "local_root": hook.prefix.prefix_dir == str(root),
                }
                for hook in hooks
            ],
        }
        temporary = artifact / f"manifest.{os.getpid()}.tmp"
        temporary.write_text(json.dumps(payload))
        temporary.replace(artifact / "manifest.json")
    finally:
        os.chdir(previous)


def _decode_hook(value: object, root: Path, artifact: Path) -> Hook:
    if not isinstance(value, dict):
        raise PreparationMissing("Invalid prepared hook description")
    description: dict[str, object] = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise PreparationMissing("Invalid prepared hook field")
        description[key] = item
    if set(description) != {*Hook._fields, "local_root"}:
        raise PreparationMissing("Invalid prepared hook description")
    if type(description["local_root"]) is not bool:
        raise PreparationMissing("Invalid prepared hook root")
    fields: list[object] = []
    for field in Hook._fields:
        item = description[field]
        if field in _SEQUENCE_FIELDS:
            if not isinstance(item, list) or not all(isinstance(s, str) for s in item):
                raise PreparationMissing(f"Invalid prepared hook {field}")
            fields.append(tuple(item))
        elif field in _BOOLEAN_FIELDS:
            if type(item) is not bool:
                raise PreparationMissing(f"Invalid prepared hook {field}")
            fields.append(item)
        else:
            if not isinstance(item, str):
                raise PreparationMissing(f"Invalid prepared hook {field}")
            if field == "prefix":
                prefix = root if description["local_root"] else Path(item)
                if not description["local_root"] and not prefix.is_relative_to(
                    artifact
                ):
                    raise PreparationMissing("Prepared hook escapes its artifact")
                fields.append(Prefix(str(prefix)))
            else:
                fields.append(item)
    # Type-boundary rationale: pre-commit's NamedTuple accepts heterogeneous
    # fields; the manifest boundary above validates every field before creation.
    return Hook._make(fields)


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Only sealed Hook descriptions and healthy existing environments are consumed; repository Store resolution and installation belong exclusively to prepare_hooks.",
)
def run_prepared_hooks(root: Path, hook_id: str, files: tuple[str, ...] | None) -> int:
    """Execute a prepared hook without repository resolution or installation."""
    root = root.resolve()
    artifact = _artifact(root)
    try:
        payload: object = json.loads((artifact / "manifest.json").read_text())
        if not isinstance(payload, dict) or payload.get("identity") != _identity(root):
            raise PreparationMissing("Stale prepared hooks")
        include, exclude, descriptions = (
            payload.get("files"),
            payload.get("exclude"),
            payload.get("hooks"),
        )
        if not isinstance(include, str) or not isinstance(exclude, str):
            raise PreparationMissing("Invalid prepared hook filters")
        if not isinstance(descriptions, list):
            raise PreparationMissing("Invalid prepared hook inventory")
        hooks = tuple(_decode_hook(value, root, artifact) for value in descriptions)
        selected = tuple(
            hook for hook in hooks if hook.id == hook_id or hook.alias == hook_id
        )
        if not selected:
            raise PreparationMissing(f"Hook {hook_id!r} is not prepared")
        for hook in selected:
            if not _hook_installed(hook):
                raise PreparationMissing(f"Hook {hook.id!r} environment is unavailable")
        previous = Path.cwd()
        try:
            os.chdir(root)
            filenames = (
                files
                if files is not None
                else tuple(
                    subprocess.check_output(("git", "ls-files", "-z"))
                    .decode()
                    .rstrip("\0")
                    .split("\0")
                )
            )
            classifier = Classifier.from_config(filenames, include, exclude)
            failed = False
            diff = _get_diff()
            for hook in selected:
                status, diff = _run_single_hook(
                    classifier, hook, set(), 80, diff, False, False
                )
                failed = failed or status
                if status and hook.fail_fast:
                    break
            return int(failed)
        finally:
            os.chdir(previous)
    except (OSError, ValueError, KeyError) as error:
        print(
            f"Prepared hooks unavailable: {error}. Run `{_PREPARE}`.", file=sys.stderr
        )
        return 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hook-id", required=True)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--all-files", action="store_true")
    scope.add_argument("--files", nargs="*")
    arguments = parser.parse_args()
    return run_prepared_hooks(
        Path.cwd(),
        arguments.hook_id,
        None if arguments.all_files else tuple(arguments.files),
    )


if __name__ == "__main__":
    raise SystemExit(main())
