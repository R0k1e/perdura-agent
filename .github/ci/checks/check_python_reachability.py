#!/usr/bin/env python3
"""Python module reachability gate for the perdura application package.

Module reachability is a property of an application, not of a library: an
application has a composition root to walk from, while a library's reachable
surface is its public API, defined by consumers a static graph cannot see. Only
``packages/perdura/src`` is scanned for that reason. ``perdura-abi`` and ``perdura-sdk``
are libraries and ``apps/perdura-cli`` is an entrypoint package whose Typer
commands register dynamically; vulture keeps covering all four roots at symbol
level, which is the analysis that is meaningful for a library.

This check judges the whole tree and takes no path scope, which is not an
oversight. Whether a module is reachable is a property of the graph, not of a
file, so a diff-scoped run cannot answer it: three separate members have each
shipped a declared surface that nothing constructs, and none of the three would
have been visible to a check that looked only at what that member changed. A
narrowed variant of this check would report a clean result while the defect it
exists to catch walked past it.

An import graph is not the whole reachability graph, so every non-import entry
is **declared** rather than inferred:

- ``CLI_ENTRYPOINT`` is the console script in ``apps/perdura-cli/pyproject.toml``.
- ``SUBPROCESS_ENTRYPOINTS`` are modules executed in a child process, through
  ``-m`` or an isolated script whose standard-library-only bootstrap skips site.
  Omitting the sandbox bootstrap falsely condemns the whole sandbox-side tree.
- Tool entrypoints are derived rather than declared: every application module
  imported by a script under ``TOOL_SOURCE_ROOTS``. Deriving them keeps the
  exemption evidence-based, because a module stops being exempt the moment no
  tool imports it. A hand-written list would let anything silence this check by
  naming itself.
- Plugin entrypoints are read from each ``plugin.json`` manifest, which is the
  same declaration the plugin host loads at runtime. The declaration names a
  package-relative file, so it is resolved against the manifest's own directory
  rather than parsed as a dotted module path.
- A plugin implementation module is reached by the reference that names it: a
  ``PluginImplementationReference(..., module="<dotted name>")`` whose module
  is a string literal is an edge from the module that constructs it, because
  the plugin host imports exactly that name on first use. A reference built
  from anything but a literal names no module this check can follow.
- A CLI ``CommandDeclaration`` names the module that is imported when its
  command runs, and ``import_module("<dotted name>")`` imports the module it
  names. A string literal in that position is an edge.
- A ``PluginCallableReference`` names a module inside its package. Its literal
  module is resolved from the nearest ``plugin.json`` source root; captured
  namespace references retain their original source-module edge. The
  ``package_module_reference`` normalizer names that source module directly.

Importing a module executes every ancestor package ``__init__``, so an edge is
added for each ancestor. A package whose ``__init__`` re-exports its submodules
therefore keeps them reachable -- and a package nothing imports keeps none of
them, which is how an island of mutually-importing modules is detected.
"""

from __future__ import annotations

import ast
import json
import sys
from collections import deque
from pathlib import Path

from perdura.abi.plugin.module_reference import normalize_plugin_module

REPOSITORY_ROOT = Path(__file__).resolve().parents[3]

APPLICATION_ROOT = REPOSITORY_ROOT / "packages/perdura/src"

# Import targets resolve across every package that shares the ``perdura`` namespace,
# but only APPLICATION_ROOT modules are judged.
NAMESPACE_ROOTS = (
    APPLICATION_ROOT,
    REPOSITORY_ROOT / "apps/perdura-cli/src",
    REPOSITORY_ROOT / "packages/perdura-abi/src",
    REPOSITORY_ROOT / "packages/perdura-sdk/src",
)

CLI_ENTRYPOINT = "perdura.__main__"

# Modules executed as child-process entrypoints. Declared, not inferred:
# an isolated script or ``-m`` launch has no import edge from its parent.
SUBPROCESS_ENTRYPOINTS = (
    "perdura.infra.plugin.builtin_declaration_documents",
    "perdura.infra.process.broker_server",
    "perdura.infra.process.workload_entry",
    "perdura.infra.runtime.sandbox.bootstrap",
)

# Repository validation tools live outside the application source graph, so no
# import edge reaches what they use. Their own imports are the evidence.
TOOL_SOURCE_ROOTS = (
    REPOSITORY_ROOT / ".github/ci/checks",
    REPOSITORY_ROOT / "tools",
)

PLUGIN_MANIFEST_NAME = "plugin.json"
PLUGIN_MANIFEST_EXTENSION_KEY = "dev.perdura"

IMPLEMENTATION_REFERENCE_CALLS = frozenset(
    {
        "PluginImplementationReference",
        "PluginCallableReference",
        "package_module_reference",
    }
)
IMPLEMENTATION_REFERENCE_MODULE_KEYWORD = "module"
# Calls that import the module named by one positional string literal.
POSITIONAL_MODULE_CALLS = {"CommandDeclaration": 1, "import_module": 0}


def _module_name(path: Path, root: Path) -> str:
    relative = path.relative_to(root).with_suffix("")
    parts = list(relative.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _index_modules() -> dict[str, Path]:
    modules: dict[str, Path] = {}
    for root in NAMESPACE_ROOTS:
        if not root.is_dir():
            continue
        for path in root.rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            modules[_module_name(path, root)] = path
    return modules


def _manifest_entrypoints() -> tuple[str, ...]:
    """Return the module of every ``<package-relative file>:<callable>`` manifest."""

    entrypoints: list[str] = []
    for manifest in sorted(APPLICATION_ROOT.rglob(PLUGIN_MANIFEST_NAME)):
        document = json.loads(manifest.read_text(encoding="utf-8"))
        extension = document.get("extensions", {}).get(
            PLUGIN_MANIFEST_EXTENSION_KEY, {}
        )
        target = extension.get("entrypoint")
        if not isinstance(target, str):
            continue
        relative_path, separator, callable_name = target.partition(":")
        if not separator or not relative_path or not callable_name:
            raise SystemExit(
                "check_python_reachability.py: plugin entrypoint must use "
                f"'<file>:<callable>' syntax; manifest={manifest} "
                f"entrypoint={target!r}"
            )
        entrypoints.append(
            _module_name(manifest.parent / relative_path, APPLICATION_ROOT)
        )
    return tuple(entrypoints)


def _implementation_reference_module(node: ast.Call, source: Path) -> str | None:
    """Resolve a literal implementation, command or package reference."""

    function = node.func
    name = (
        function.id
        if isinstance(function, ast.Name)
        else function.attr
        if isinstance(function, ast.Attribute)
        else None
    )
    if name is not None and name in POSITIONAL_MODULE_CALLS:
        literal = node.args[POSITIONAL_MODULE_CALLS[name] :][:1]
        if literal and isinstance(literal[0], ast.Constant):
            return str(literal[0].value)
        return None
    if name not in IMPLEMENTATION_REFERENCE_CALLS:
        return None
    for keyword in node.keywords:
        if keyword.arg != IMPLEMENTATION_REFERENCE_MODULE_KEYWORD:
            continue
        value = keyword.value
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            reference = value.value
            if name != "PluginCallableReference":
                return reference
            reference = normalize_plugin_module(reference)
            if reference.startswith("perdura."):
                return reference
            for root in source.parents:
                if not (root / PLUGIN_MANIFEST_NAME).is_file():
                    continue
                relative = (
                    Path(reference)
                    if reference.endswith(".py")
                    else Path(*reference.split(".")).with_suffix(".py")
                )
                target = root / relative
                if not target.is_file():
                    target = target.with_suffix("") / "__init__.py"
                if target.is_file():
                    return _module_name(target, APPLICATION_ROOT)
                return None
    return None


def _imported_names(path: Path, module: str, is_package: bool) -> set[str]:
    """Return every dotted name one module's import statements can refer to.

    Both ``mod`` and ``mod.attr`` are emitted for a ``from mod import attr``,
    because the attribute may itself be a submodule; resolution decides which
    reading is real. An implementation or command reference counts as an
    import of the module it names.
    """

    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError as error:
        raise SystemExit(
            f"check_python_reachability.py: cannot parse {path}: {error}"
        ) from error

    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            referenced = _implementation_reference_module(node, path)
            if referenced is not None:
                names.add(referenced)
            continue
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
            continue
        if not isinstance(node, ast.ImportFrom):
            continue
        if node.level:
            own_parts = module.split(".")
            anchor = own_parts if is_package else own_parts[:-1]
            ascent = node.level - 1
            if ascent:
                anchor = anchor[: len(anchor) - ascent]
            base = ".".join(anchor)
            target = f"{base}.{node.module}" if node.module else base
        else:
            target = node.module or ""
        if not target:
            continue
        names.add(target)
        names.update(f"{target}.{alias.name}" for alias in node.names)
    return names


def _tool_entrypoints(modules: dict[str, Path]) -> tuple[str, ...]:
    """Return every application module a repository validation tool imports."""

    reached: set[str] = set()
    for root in TOOL_SOURCE_ROOTS:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.py")):
            for name in _imported_names(path, path.stem, False):
                parts = name.split(".")
                while parts:
                    candidate = ".".join(parts)
                    if candidate in modules:
                        reached.add(candidate)
                        break
                    parts.pop()
    return tuple(sorted(reached))


def _ancestors(module: str, modules: dict[str, Path]) -> set[str]:
    parts = module.split(".")
    return {
        ".".join(parts[:index])
        for index in range(1, len(parts))
        if ".".join(parts[:index]) in modules
    }


def _edges(module: str, modules: dict[str, Path]) -> set[str]:
    """Return every module made reachable by importing ``module``."""

    path = modules[module]
    reached = _ancestors(module, modules)
    for name in _imported_names(path, module, path.name == "__init__.py"):
        parts = name.split(".")
        while parts:
            candidate = ".".join(parts)
            if candidate in modules:
                reached.add(candidate)
                reached.update(_ancestors(candidate, modules))
                break
            parts.pop()
    return reached


def _reachable(modules: dict[str, Path]) -> set[str]:
    declared = (
        CLI_ENTRYPOINT,
        *SUBPROCESS_ENTRYPOINTS,
        *_tool_entrypoints(modules),
        *_manifest_entrypoints(),
    )
    missing = sorted(name for name in declared if name not in modules)
    if missing:
        raise SystemExit(
            "check_python_reachability.py: declared entrypoint does not exist; "
            f"missing={missing}"
        )

    seen: set[str] = set()
    queue = deque(declared)
    while queue:
        current = queue.popleft()
        if current in seen:
            continue
        seen.add(current)
        queue.extend(edge for edge in _edges(current, modules) if edge not in seen)
    return seen


def main() -> int:
    modules = _index_modules()
    reachable = _reachable(modules)
    unreachable = sorted(
        name
        for name, path in modules.items()
        if APPLICATION_ROOT in path.parents and name not in reachable
    )
    if not unreachable:
        print(
            "[check_python_reachability] OK: "
            f"{len(reachable)} module(s) reachable, none orphaned."
        )
        return 0

    print(
        f"[check_python_reachability] {len(unreachable)} unreachable module(s) "
        "under packages/perdura/src:",
        file=sys.stderr,
    )
    for name in unreachable:
        print(
            f"  {name}  ({modules[name].relative_to(REPOSITORY_ROOT)})", file=sys.stderr
        )
    print(
        "\nA module is live only through an import edge from the composition "
        "root, a declared subprocess entrypoint, a plugin manifest "
        "entrypoint, or a plugin implementation reference. Wire it, declare "
        "it, or delete it.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
