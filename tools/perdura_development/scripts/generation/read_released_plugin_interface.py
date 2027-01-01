"""Read what a release published in ``perdura.abi.plugin``, from its own source.

Unpack the tag, then read it::

    git archive v0.1.4 packages/perdura-abi/src | tar -x -C <directory>
    uv run python -m \\
      tools.perdura_development.scripts.generation.read_released_plugin_interface \\
      v0.1.4 <directory>

This writes the names, members and parameters to
``released_plugin_interface.json``. What the reading names stays in the Plugin
interface.
"""

from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path

from tools.perdura_development.scripts.audits.released_public_abi import (
    RELEASED_PLUGIN_INTERFACE_RELPATH,
)

_REPOSITORY = Path(__file__).resolve().parents[4]
_PLUGIN = "packages/perdura-abi/src/perdura/abi/plugin"


def _parameters(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    arguments = node.args
    return [
        argument.arg
        for argument in (
            *arguments.posonlyargs,
            *arguments.args,
            *arguments.kwonlyargs,
        )
    ]


def _declared(body: list[ast.stmt]) -> dict[str, object]:
    """Each public name of a body: a function's parameters, a class's members."""

    found: dict[str, object] = {}
    for node in body:
        match node:
            case ast.ClassDef():
                found[node.name] = _declared(node.body)
            case ast.FunctionDef() | ast.AsyncFunctionDef():
                found[node.name] = _parameters(node)
            case ast.TypeAlias(name=ast.Name(id=name)):
                found[name] = None
            case ast.AnnAssign(target=ast.Name(id=name)):
                found[name] = None
            case ast.Assign():
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        found[target.id] = None
    return {name: what for name, what in found.items() if not name.startswith("_")}


def _exported(tree: ast.Module) -> list[str]:
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "__all__"
            for target in node.targets
        ):
            return list(ast.literal_eval(node.value))
    return []


def read_modules(source: Path) -> dict[str, dict[str, object]]:
    modules: dict[str, dict[str, object]] = {}
    for file in sorted((source / _PLUGIN).rglob("*.py")):
        tree = ast.parse(file.read_text(encoding="utf-8"), filename=str(file))
        declared = {**dict.fromkeys(_exported(tree)), **_declared(tree.body)}
        if declared:
            path = file.relative_to(source).as_posix()
            modules[path] = dict(sorted(declared.items()))
    return modules


def _rendered(release: str, modules: dict[str, dict[str, object]]) -> str:
    """The reading as JSON with one symbol on a line."""

    rows = ",\n".join(
        f"  {json.dumps(path)}: {{\n"
        + ",\n".join(
            f"   {json.dumps(name)}: {json.dumps(what)}" for name, what in names.items()
        )
        + "\n  }"
        for path, names in modules.items()
    )
    return f'{{\n "release": {json.dumps(release)},\n "modules": {{\n{rows}\n }}\n}}\n'


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release", help="the tag that was unpacked")
    parser.add_argument("source", type=Path, help="the directory it is in")
    arguments = parser.parse_args()
    (_REPOSITORY / RELEASED_PLUGIN_INTERFACE_RELPATH).write_text(
        _rendered(arguments.release, read_modules(arguments.source)), encoding="utf-8"
    )


if __name__ == "__main__":
    main()
