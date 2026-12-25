"""Committed-tree import reachability for member test selection."""

from __future__ import annotations

import ast
import textwrap
import tomllib
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from pydantic import BaseModel, ConfigDict, Field
from repository_inventory import (
    repository_head_blobs,
    repository_head_regular_files,
)

# The library tests drive a real browser with.
_BROWSER_DRIVER = "playwright"
# Upper bound keeping the Host-assembly stop list confined to the few
# composition roots rather than growing into a feature registry.
MAX_HOST_ASSEMBLY_MODULES = 20


class _PytestOptions(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    pythonpath: tuple[str, ...] = (".",)


class _PytestTool(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    ini_options: _PytestOptions = _PytestOptions()


class _PythonPaths(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    source: tuple[str, ...]


class _PerduraTool(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore", populate_by_name=True)
    python_paths: _PythonPaths | None = Field(default=None, alias="python-paths")


class _ProjectTools(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    pytest: _PytestTool = _PytestTool()
    perdura: _PerduraTool = _PerduraTool()


class _Project(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    tool: _ProjectTools = _ProjectTools()


class DynamicLoader(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    module: str
    paths: tuple[str, ...]


class DependenceSelection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    dynamic_loaders: tuple[DynamicLoader, ...] = ()
    import_roots: tuple[str, ...] = ()
    host_assembly_modules: tuple[str, ...] = ()


class DependenceResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    files: tuple[str, ...]
    fallbacks: tuple[str, ...] = ()
    stopped_at_boundary: bool = False


def _validate_stop_at(stop_at: tuple[str, ...], sources: dict[str, bytes]) -> None:
    if len(stop_at) > MAX_HOST_ASSEMBLY_MODULES:
        raise ValueError(
            f"too many host assembly modules: {len(stop_at)} > "
            f"{MAX_HOST_ASSEMBLY_MODULES}"
        )
    if len(set(stop_at)) != len(stop_at):
        raise ValueError("duplicate host assembly module")
    for path in stop_at:
        if not path.endswith(".py") or path not in sources:
            raise ValueError(f"unknown host assembly module: {path}")


def _within(path: str, root: str) -> bool:
    return root == "." or path == root or path.startswith(root.rstrip("/") + "/")


def _head_files(repository: Path) -> dict[str, bytes]:
    """Read blobs in one process; never execute or import the judged tree."""
    listed = repository_head_regular_files(repository)
    paths = [
        path for path in listed if path.endswith(".py") or path == "pyproject.toml"
    ]
    return repository_head_blobs(repository, tuple(paths))


def _module_name(path: str, root: str) -> str:
    relative = PurePosixPath(path).relative_to(root)
    parts = relative.with_suffix("").parts
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _dynamic_module_names(nodes: tuple[ast.AST, ...]) -> set[str]:
    import_calls = {"import_module", "__import__"}
    for node in nodes:
        if isinstance(node, ast.ImportFrom) and node.module == "importlib":
            import_calls.update(
                alias.asname or alias.name
                for alias in node.names
                if alias.name == "import_module"
            )
    names: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Call):
            function = node.func
            name = (
                function.id
                if isinstance(function, ast.Name)
                else function.attr
                if isinstance(function, ast.Attribute)
                else ""
            )
            if name in import_calls:
                arguments = list(node.args[:1]) + [
                    keyword.value for keyword in node.keywords if keyword.arg == "name"
                ]
                names.update(
                    argument.value
                    for argument in arguments
                    if isinstance(argument, ast.Constant)
                    and isinstance(argument.value, str)
                )
        elif isinstance(node, (ast.List, ast.Tuple)):
            for flag, target in zip(node.elts, node.elts[1:], strict=False):
                if (
                    isinstance(flag, ast.Constant)
                    and flag.value == "-m"
                    and isinstance(target, ast.Constant)
                    and isinstance(target.value, str)
                ):
                    names.add(target.value)
                    # `-m` on a package runs the package's `__main__`.
                    names.add(f"{target.value}.__main__")
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if node.value is not None and any(
                isinstance(target, ast.Name) and target.id == "pytest_plugins"
                for target in targets
            ):
                names.update(
                    value.value
                    for value in ast.walk(node.value)
                    if isinstance(value, ast.Constant) and isinstance(value.value, str)
                )
    return names


def _child_program_names(source: str) -> set[str]:
    """Modules imported by a program a module holds as a string to run elsewhere."""
    if "import " not in source:
        return set()
    try:
        nodes = tuple(ast.walk(ast.parse(textwrap.dedent(source))))
    except (SyntaxError, ValueError):
        return set()
    names = _dynamic_module_names(nodes)
    for node in nodes:
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def _spelling_modules(
    candidates: set[tuple[str, ...]],
    literals: dict[str, set[str]],
    components: dict[str, set[str]],
) -> set[str]:
    """Modules with one literal equal to a path, or literals naming each part."""
    spelled = {"/".join(parts) for parts in candidates}
    return {
        module
        for module, strings in literals.items()
        if not strings.isdisjoint(spelled)
        or any(components[module].issuperset(parts) for parts in candidates)
    }


def _path_readers(
    path: str,
    root: str,
    literals: dict[str, set[str]],
    components: dict[str, set[str]],
) -> set[str]:
    """Modules that can read a file in a source root that is not a Python package.

    No Python package holds the file, so a bare name cannot locate it: a module
    reads it by spelling its path, its path from the root's project directory
    (the root's parent), or a directory path from that project directory down
    of at least two parts. A path is spelled by one literal or by literals
    naming each of its parts, as in `REPO_ROOT / "scripts" / "install.sh"`.
    A module inside the project directory, or inside the root when the project
    directory is the repository, also reads it by the names package data uses.
    No reader selects no unit test.
    """
    target = PurePosixPath(path)
    project = PurePosixPath(root).parent
    top = project == PurePosixPath(".")
    candidates = {target.parts}
    if not top:
        candidates.add(target.relative_to(project).parts)
    candidates.update(
        parent.parts
        for parent in target.parents
        if (parent == project or project in parent.parents) and len(parent.parts) > 1
    )
    candidates = {parts for parts in candidates if len(parts) > 1}
    local = {target.name, path, target.parent.as_posix(), target.parent.name}
    local_root = root if top else project.as_posix()
    return _spelling_modules(candidates, literals, components) | {
        module
        for module, strings in literals.items()
        if _within(module, local_root) and not strings.isdisjoint(local)
    }


def select_unit_files(
    repository: Path,
    changed_paths: tuple[str, ...],
    unit_files: tuple[str, ...],
    source_roots: tuple[str, ...],
    test_roots: tuple[str, ...],
    global_paths: tuple[str, ...],
    selection: DependenceSelection,
) -> DependenceResult:
    """Return reverse import reach, or explicit complete-unit fallbacks."""
    return select_test_files_for(
        repository,
        (changed_paths,),
        unit_files,
        source_roots,
        test_roots,
        global_paths,
        selection,
    )[0]


def select_front_end_files(
    repository: Path,
    test_files: tuple[str, ...],
    source_roots: tuple[str, ...],
    test_roots: tuple[str, ...],
    selection: DependenceSelection,
    front_end_root: str,
) -> DependenceResult:
    """Test files that exercise the front end, directly or through test support.

    A test exercises it when its own side of the code imports the browser driver
    or names a program or directory under the front-end root. Product modules
    that do so do not count.
    """
    try:
        graph = _build_graph(repository, set(), source_roots, test_roots, selection)
    except Exception as error:
        return DependenceResult(
            files=tuple(sorted(test_files)),
            fallbacks=(f"graph_failure:{type(error).__name__}",),
        )
    support = {
        path
        for path in graph.sources
        if any(_within(path, root) for root in test_roots)
    }
    driving = {
        path
        for path in support
        if _exercises_front_end(graph.sources[path], front_end_root)
    }
    queue = deque(driving)
    while queue:
        dependency = queue.popleft()
        # A conftest is an edge of every test below it, not a driver of them.
        if PurePosixPath(dependency).name == "conftest.py":
            continue
        for importer in support - driving:
            if dependency in graph.edges.get(importer, ()):
                driving.add(importer)
                queue.append(importer)
    return DependenceResult(files=tuple(sorted(driving.intersection(test_files))))


def _exercises_front_end(source: bytes, front_end_root: str) -> bool:
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant):
            value = node.value
            if isinstance(value, str) and value.startswith(f"{front_end_root}/"):
                return True
            continue
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            modules = [node.module or ""]
        else:
            continue
        if any(module.split(".")[0] == _BROWSER_DRIVER for module in modules):
            return True
    return False


def select_test_files_for(
    repository: Path,
    path_sets: tuple[tuple[str, ...], ...],
    test_files: tuple[str, ...],
    source_roots: tuple[str, ...],
    test_roots: tuple[str, ...],
    global_paths: tuple[str, ...],
    selection: DependenceSelection,
    *,
    stop_at: tuple[str, ...] = (),
) -> tuple[DependenceResult, ...]:
    """Select for several changed-path sets over one graph of the judged tree."""
    complete = tuple(sorted(test_files))
    results: list[DependenceResult | None] = []
    for changed_paths in path_sets:
        fallbacks = tuple(
            f"global_path:{path}"
            for path in changed_paths
            if any(_within(path, root) for root in global_paths)
        )
        results.append(
            DependenceResult(files=complete, fallbacks=fallbacks) if fallbacks else None
        )
    pending = tuple(
        paths
        for paths, result in zip(path_sets, results, strict=True)
        if result is None
    )
    if pending:
        try:
            selected = iter(
                _select(
                    repository,
                    pending,
                    test_files,
                    source_roots,
                    test_roots,
                    selection,
                    stop_at,
                )
            )
        except Exception as error:
            failure = DependenceResult(
                files=complete,
                fallbacks=(f"graph_failure:{type(error).__name__}",),
            )
            selected = iter(failure for _ in pending)
        results = [next(selected) if result is None else result for result in results]
    return tuple(result for result in results if result is not None)


@dataclass(frozen=True)
class _Graph:
    """The committed tree's import edges, by repository path."""

    sources: dict[str, bytes]
    edges: dict[str, set[str]]
    literals: dict[str, set[str]]
    roots: tuple[str, ...]
    project: _Project
    parse_failures: tuple[str, ...]


def _build_graph(
    repository: Path,
    changed_paths: set[str],
    source_roots: tuple[str, ...],
    test_roots: tuple[str, ...],
    selection: DependenceSelection,
) -> _Graph:
    blobs = _head_files(repository)
    project = _Project.model_validate(
        tomllib.loads(blobs.get("pyproject.toml", b"").decode())
    )
    pythonpath = project.tool.pytest.ini_options.pythonpath
    # Python source roots have their own import namespace; non-Python roots
    # remain eligible for data ownership without becoming module prefixes.
    roots = tuple(dict.fromkeys((*source_roots, *pythonpath, *selection.import_roots)))
    governed = (*source_roots, *test_roots, *pythonpath, *selection.import_roots)
    sources = {
        path: blob
        for path, blob in blobs.items()
        if path.endswith(".py") and any(_within(path, root) for root in governed)
    }
    modules: dict[str, set[str]] = defaultdict(set)
    # Include deleted modules as names, so surviving importers retain edges.
    for path in sources.keys() | {
        path for path in changed_paths if path.endswith(".py")
    }:
        for root in roots:
            if _within(path, root):
                modules[_module_name(path, root)].add(path)
    trees: dict[str, ast.Module] = {}
    parse_failures: list[str] = []
    for path, blob in sources.items():
        try:
            trees[path] = ast.parse(blob, filename=path)
        except SyntaxError:
            if path in changed_paths:
                parse_failures.append(f"parse_failure:{path}")
            else:
                raise
    edges: dict[str, set[str]] = defaultdict(set)
    literals: dict[str, set[str]] = {}
    for path, tree in trees.items():
        nodes = tuple(ast.walk(tree))
        names = _dynamic_module_names(nodes)
        strings: set[str] = set()
        for node in nodes:
            if isinstance(node, ast.Import):
                names.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    for root in roots:
                        if _within(path, root):
                            module = _module_name(path, root)
                            package = (
                                module.split(".")
                                if path.endswith("/__init__.py")
                                else module.split(".")[:-1]
                            )
                            prefix = package[: len(package) - node.level + 1]
                            base = ".".join(
                                (*prefix, *([node.module] if node.module else []))
                            )
                            names.add(base)
                            names.update(f"{base}.{alias.name}" for alias in node.names)
                else:
                    base = node.module or ""
                    names.add(base)
                    names.update(f"{base}.{alias.name}" for alias in node.names)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                strings.add(node.value)
                if "." in node.value and node.value in modules:
                    names.add(node.value)
                names.update(_child_program_names(node.value))
        literals[path] = strings
        for name in names:
            parts = name.split(".")
            for count in range(1, len(parts) + 1):
                edges[path].update(modules.get(".".join(parts[:count]), ()))
        name = PurePosixPath(path).name
        if any(_within(path, root) for root in test_roots) and (
            name == "conftest.py"
            or name.startswith("test_")
            or name.endswith("_test.py")
        ):
            for parent in PurePosixPath(path).parents:
                conftest = (parent / "conftest.py").as_posix()
                if conftest in sources and conftest != path:
                    edges[path].add(conftest)
    for loader in selection.dynamic_loaders:
        owners = modules.get(loader.module)
        if not owners:
            raise ValueError(f"unknown dynamic loader: {loader.module}")
        loaded = {
            path
            for path in sources
            if any(_within(path, root) for root in loader.paths)
        }
        if not loaded:
            raise ValueError(f"empty dynamic loader: {loader.module}")
        for owner in owners:
            edges[owner].update(loaded)
    return _Graph(
        sources=sources,
        edges=edges,
        literals=literals,
        roots=roots,
        project=project,
        parse_failures=tuple(sorted(parse_failures)),
    )


def _select(
    repository: Path,
    path_sets: tuple[tuple[str, ...], ...],
    test_files: tuple[str, ...],
    source_roots: tuple[str, ...],
    test_roots: tuple[str, ...],
    selection: DependenceSelection,
    stop_at: tuple[str, ...],
) -> tuple[DependenceResult, ...]:
    changed_paths = {path for paths in path_sets for path in paths}
    graph = _build_graph(repository, changed_paths, source_roots, test_roots, selection)
    if graph.parse_failures:
        failure = DependenceResult(
            files=tuple(sorted(test_files)), fallbacks=graph.parse_failures
        )
        return tuple(failure for _ in path_sets)
    sources = graph.sources
    if stop_at:
        _validate_stop_at(stop_at, sources)
    barriers = set(stop_at)
    edges = graph.edges
    literals = graph.literals
    roots = graph.roots
    project = graph.project
    # Package data is read by bare names joined to a package location; every
    # other source root is reached only through a spelled path. Without the
    # declared Python source paths every root keeps the package-data rule.
    python_paths = project.tool.perdura.python_paths
    path_roots = (
        ()
        if python_paths is None
        else tuple(
            root
            for root in source_roots
            if not any(_within(root, package) for package in python_paths.source)
        )
    )
    components = {
        module: {part for value in strings for part in value.split("/")}
        for module, strings in literals.items()
    }
    reverse: dict[str, set[str]] = defaultdict(set)
    for importer, dependencies in edges.items():
        for dependency in dependencies:
            reverse[dependency].add(importer)

    def reach(paths: tuple[str, ...]) -> DependenceResult:
        changed: set[str] = set()
        fallbacks: list[str] = []
        for path in paths:
            if path.endswith(".py"):
                changed.add(path)
                # A file no import root can import, such as one under `.github`,
                # runs only by its path, so the modules spelling it reach it.
                parts = PurePosixPath(path).parts
                importable = any(
                    _within(path, root)
                    and all(
                        part.isidentifier()
                        for part in _module_name(path, root).split(".")
                    )
                    for root in roots
                )
                if not importable and len(parts) > 1:
                    changed.update(_spelling_modules({parts}, literals, components))
                continue
            if not any(_within(path, root) for root in (*source_roots, *test_roots)):
                continue
            path_root = next((root for root in path_roots if _within(path, root)), None)
            if path_root is not None:
                changed.update(_path_readers(path, path_root, literals, components))
                continue
            target = PurePosixPath(path)
            is_fixture = any(_within(path, root) for root in test_roots)
            owners = {
                module
                for module, strings in literals.items()
                if (
                    not is_fixture
                    or (
                        PurePosixPath(module).name.startswith("test_")
                        and any(_within(module, root) for root in test_roots)
                    )
                )
                and any(
                    value
                    in {target.name, path, target.parent.as_posix(), target.parent.name}
                    for value in strings
                )
            }
            if not owners and not is_fixture:
                for parent in target.parents:
                    owners = {
                        module
                        for module in sources
                        if PurePosixPath(module).parent == parent
                    }
                    if owners:
                        break
            if owners:
                changed.update(owners)
            else:
                fallbacks.append(f"unowned_input:{path}")
        if fallbacks:
            return DependenceResult(
                files=tuple(sorted(test_files)), fallbacks=tuple(sorted(fallbacks))
            )
        stopped = False
        queue = deque(changed)
        while queue:
            dependency = queue.popleft()
            if dependency in barriers:
                stopped = True
                continue
            for importer in reverse.get(dependency, ()):
                if importer not in changed:
                    changed.add(importer)
                    queue.append(importer)
        return DependenceResult(
            files=tuple(sorted(changed.intersection(test_files))),
            stopped_at_boundary=stopped,
        )

    return tuple(reach(paths) for paths in path_sets)
