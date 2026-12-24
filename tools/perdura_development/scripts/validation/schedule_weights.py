"""The order a sharded run hands its scheduling units to `--dist loadgroup`.

A scheduling unit is what xdist keeps on one worker: the tests sharing one
`xdist_group` name, or one undeclared test. xdist dispatches units
in the order the run collected them. A unit that starts late on an otherwise
idle run is what the run waits for, so the heaviest units go first.

How heavy a unit is comes from
`tools/perdura_development/config/test-schedule-weights.toml`, a checked-in
table derived from a final gate's own `--durations=0` report by `derive` below. It is
a scheduling hint, not a budget: a stale or missing entry only makes the order
less good, never a run red or a test skipped. A unit the table does not name
follows every named one, ordered by how many tests it holds, which is the order
xdist itself chose before the gate took the order over.
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, PositiveInt, ValidationError

WEIGHTS_FILE = "tools/perdura_development/config/test-schedule-weights.toml"
DERIVE_THRESHOLD_SECONDS = 10

# One line of pytest's `--durations` report: `12.34s call     <node id>`.
_DURATION_LINE = re.compile(r"^(\d+(?:\.\d+)?)s (?:setup|call|teardown)\s+(\S+)\s*$")


class ScheduleWeights(BaseModel):
    """The checked-in weight, in whole seconds, of each named scheduling unit."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    weights: dict[str, PositiveInt]


def scheduling_unit(node_id: str, group_names: Iterable[str]) -> str:
    """Name the unit xdist's `loadgroup` keeps on one worker for one test.

    xdist names a test's group by joining every `xdist_group` name the test
    carries, sorted and deduplicated, with `_`; a test that carries none is
    its own unit.
    """

    names = sorted({str(name) for name in group_names})
    return "_".join(names) if names else node_id


def heaviest_first[Item](
    units: Sequence[tuple[str, Item]],
    weights: Mapping[str, int],
) -> list[Item]:
    """Reorder `(unit, item)` pairs so the heaviest unit is dispatched first.

    Units the table names come first, heaviest first. The rest follow with the
    unit holding the most tests first. Ties keep the unit's first collected
    position, and a unit's items keep their collected order and stay adjacent,
    so the result is a permutation of the input that a fixture shared inside a
    unit sees in the same sequence.
    """

    members: dict[str, list[Item]] = {}
    for unit, item in units:
        members.setdefault(unit, []).append(item)
    first_position = {unit: position for position, unit in enumerate(members)}

    def rank(unit: str) -> tuple[int, int, int, int]:
        weight = weights.get(unit)
        if weight is None:
            return (1, 0, -len(members[unit]), first_position[unit])
        return (0, -weight, 0, first_position[unit])

    return [item for unit in sorted(members, key=rank) for item in members[unit]]


class NodeList(BaseModel):
    """`{"schema_version": 1, "nodes": [...]}`: the pytest node ids an engine
    asks a gate to run first."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal[1]
    nodes: tuple[str, ...]


def load_node_list(path: Path) -> tuple[str, ...]:
    """Read and validate one node list file."""

    try:
        return NodeList.model_validate_json(path.read_bytes()).nodes
    except (OSError, ValidationError) as error:
        raise ValueError(
            "location=schedule_weights.load_node_list "
            "cause=the node list is unreadable "
            f"context=path={path} error={error} "
            'expected={"schema_version": 1, "nodes": [<pytest node ids>]}'
        ) from error


def names_node(listed: str, node_id: str) -> bool:
    # A listed id names a test, a parametrization of it, or a collector that
    # contains it: a class, a file, or a directory path a gate reported for a
    # stage it never collected.
    listed = listed.rstrip("/")
    return (
        node_id == listed
        or node_id.startswith(listed + "::")
        or node_id.startswith(listed + "[")
        or node_id.startswith(listed + "/")
    )


def priority_first[Item](
    units: Sequence[tuple[str, str, Item]],
    priority: Iterable[str],
) -> list[Item]:
    """Move every scheduling unit holding a listed node before the rest.

    `units` are `(unit, node id, item)` triples in dispatch order. A unit
    stays whole and keeps its items' order, so xdist still keeps it on one
    worker; listed units keep their relative order, and so do the others.
    A listed id that names nothing collected changes nothing.
    """

    listed = tuple(priority)
    members: dict[str, list[Item]] = {}
    first: set[str] = set()
    for unit, node_id, item in units:
        members.setdefault(unit, []).append(item)
        if any(names_node(entry, node_id) for entry in listed):
            first.add(unit)
    return [
        item
        for unit in sorted(members, key=lambda unit: unit not in first)
        for item in members[unit]
    ]


def load_weights(path: Path) -> Mapping[str, int]:
    """Read and validate the checked-in weight table."""

    try:
        document = tomllib.loads(path.read_text(encoding="utf-8"))
        return ScheduleWeights.model_validate(document).weights
    except (OSError, tomllib.TOMLDecodeError, ValidationError) as error:
        raise ValueError(
            "location=schedule_weights.load_weights "
            "cause=the schedule weight table is unreadable "
            f"context=path={path} error={error} "
            "expected=a [weights] table of scheduling unit to positive whole seconds"
        ) from error


def static_test_nodes(tree: ast.Module) -> int:
    functions = [
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            functions.extend(
                member
                for member in node.body
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef))
            )
    count = 0
    for function in functions:
        if not function.name.startswith("test_"):
            continue
        variants = 1
        for decorator in function.decorator_list:
            if not (
                isinstance(decorator, ast.Call)
                and isinstance(decorator.func, ast.Attribute)
                and decorator.func.attr == "parametrize"
                and len(decorator.args) >= 2
            ):
                continue
            values = decorator.args[1]
            if isinstance(values, (ast.List, ast.Tuple, ast.Set)):
                variants *= max(1, len(values.elts))
            elif (
                isinstance(values, ast.Call)
                and isinstance(values.func, ast.Name)
                and values.func.id == "range"
                and not values.keywords
                and 1 <= len(values.args) <= 3
                and all(
                    isinstance(arg, ast.Constant) and isinstance(arg.value, int)
                    for arg in values.args
                )
            ):
                arguments = [
                    arg.value
                    for arg in values.args
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, int)
                ]
                try:
                    if len(arguments) == 1:
                        size = len(range(arguments[0]))
                    elif len(arguments) == 2:
                        size = len(range(arguments[0], arguments[1]))
                    else:
                        size = len(range(arguments[0], arguments[1], arguments[2]))
                    variants *= max(1, size)
                except (ValueError, OverflowError):
                    pass
        count += variants
    return count


def _declared_groups(
    tree: ast.Module, scope: ast.AST, path: str
) -> dict[ast.Call, str]:
    """Name the group of each `xdist_group` mark that a part of a file holds."""

    constants = {
        target.id: node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    groups: dict[ast.Call, str] = {}
    for node in ast.walk(scope):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "xdist_group"
        ):
            continue
        value = (
            node.args[0]
            if node.args
            else next(
                (keyword.value for keyword in node.keywords if keyword.arg == "name"),
                ast.Constant(value="default"),
            )
        )
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            groups[node] = value.value
        elif isinstance(value, ast.Name) and value.id in constants:
            groups[node] = constants[value.id]
        else:
            raise ValueError(f"unresolved xdist group in {path}:{node.lineno}")
    return groups


class _TestGroups(BaseModel):
    """The groups one test function carries, and those of its parameter ids."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    always: frozenset[str]
    by_parameter: tuple[tuple[str, frozenset[str]], ...]

    def of(self, parameters: str) -> frozenset[str]:
        groups = set(self.always)
        for identifier, names in self.by_parameter:
            # Pytest joins the ids of several parameters with "-".
            if f"-{identifier}-" in f"-{parameters}-":
                groups |= names
        return frozenset(groups)


def _test_groups(tree: ast.Module, path: str) -> dict[str, _TestGroups]:
    """Read the groups of every test of a file, by `Class::function` name.

    A test carries the groups of its decorators, of its classes, of the
    `pytestmark` of its module and classes, and of a `pytest.param` with a
    literal `id`. A mark anywhere else cannot be matched to a reported test
    and is refused.
    """

    read: set[ast.Call] = set()
    tests: dict[str, _TestGroups] = {}
    assigned = {
        target.id: node.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }

    def groups_of(parts: Iterable[ast.AST]) -> frozenset[str]:
        found: set[str] = set()
        for part in parts:
            declared = _declared_groups(tree, part, path)
            read.update(declared)
            found.update(declared.values())
        return frozenset(found)

    def parameters_of(decorator: ast.expr) -> list[tuple[str, frozenset[str]]]:
        pending = [decorator]
        named: set[str] = set()
        found: list[tuple[str, frozenset[str]]] = []
        while pending:
            for node in ast.walk(pending.pop()):
                if (
                    isinstance(node, ast.Name)
                    and node.id in assigned
                    and node.id not in named
                ):
                    named.add(node.id)
                    pending.append(assigned[node.id])
                elif (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "param"
                ):
                    for keyword in node.keywords:
                        if (
                            keyword.arg == "id"
                            and isinstance(keyword.value, ast.Constant)
                            and isinstance(keyword.value.value, str)
                            and (groups := groups_of([node]))
                        ):
                            found.append((keyword.value.value, groups))
        return found

    def visit(
        scope: ast.Module | ast.ClassDef, prefix: str, inherited: frozenset[str]
    ) -> None:
        inherited |= groups_of(
            node.value
            for node in scope.body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "pytestmark"
                for target in node.targets
            )
        )
        for node in scope.body:
            if isinstance(node, ast.ClassDef):
                visit(
                    node,
                    f"{prefix}{node.name}::",
                    inherited | groups_of(node.decorator_list),
                )
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                parametrized = [
                    decorator
                    for decorator in node.decorator_list
                    if isinstance(decorator, ast.Call)
                    and isinstance(decorator.func, ast.Attribute)
                    and decorator.func.attr == "parametrize"
                ]
                tests[prefix + node.name] = _TestGroups(
                    always=inherited
                    | groups_of(
                        decorator
                        for decorator in node.decorator_list
                        if decorator not in parametrized
                    ),
                    by_parameter=tuple(
                        entry
                        for decorator in parametrized
                        for entry in parameters_of(decorator)
                    ),
                )

    visit(tree, "", frozenset())
    for mark in _declared_groups(tree, tree, path):
        if mark not in read:
            raise ValueError(
                f"xdist group on an unread declaration in {path}:{mark.lineno}"
            )
    return tests


def file_slices(
    root: Path, paths: Sequence[str], weights: Mapping[str, int], count: int
) -> tuple[tuple[str, ...], ...]:
    """Pack files before import, preserving cross-file resource groups.

    Static test counts give unmeasured files a positive weight. The measured
    table improves balance but never changes membership. Literal module
    constants used as group names are resolved without importing test modules.
    """
    if count < 1 or len(set(paths)) != len(paths):
        raise ValueError("slice count must be positive and file paths unique")
    components: list[tuple[set[str], set[str], int]] = []
    for path in sorted(paths):
        tree = ast.parse((root / path).read_bytes())
        groups = set(_declared_groups(tree, tree, path).values())
        tests = static_test_nodes(tree)
        measured = sum(
            weight for unit, weight in weights.items() if unit.startswith(f"{path}::")
        )
        members = {path}
        estimate = max(1, tests, measured)
        remaining = []
        for component_files, component_groups, component_weight in components:
            if groups & component_groups:
                members.update(component_files)
                groups.update(component_groups)
                estimate += component_weight
            else:
                remaining.append((component_files, component_groups, component_weight))
        remaining.append((members, groups, estimate))
        components = remaining
    # A bridge can connect earlier components transitively.
    merged = True
    while merged:
        merged = False
        for index, (files, groups, estimate) in enumerate(components):
            for other in range(index + 1, len(components)):
                other_files, other_groups, other_estimate = components[other]
                if groups & other_groups:
                    components[index] = (
                        files | other_files,
                        groups | other_groups,
                        estimate + other_estimate,
                    )
                    components.pop(other)
                    merged = True
                    break
            if merged:
                break
    ranked = sorted(
        components,
        key=lambda component: (
            -max(component[2], sum(weights.get(group, 0) for group in component[1])),
            min(component[0]),
        ),
    )
    selected: list[list[str]] = [[] for _ in range(count)]
    totals = [0] * count
    for files, groups, estimate in ranked:
        destination = min(range(count), key=lambda index: (totals[index], index))
        selected[destination].extend(sorted(files))
        totals[destination] += max(
            estimate, sum(weights.get(group, 0) for group in groups)
        )
    if any(not files for files in selected):
        raise ValueError("slice count exceeds independent file groups")
    return tuple(tuple(sorted(files)) for files in selected)


def derive_weights(
    durations_report: str,
    root: Path,
    threshold_seconds: int = DERIVE_THRESHOLD_SECONDS,
) -> dict[str, int]:
    """Sum a `--durations=0` report into whole seconds per scheduling unit.

    The report names each test by its pytest node id, so the groups come from
    the test sources below `root`. Units lighter than the threshold are left
    out: their order among themselves does not move the run's end.
    """

    files: dict[str, dict[str, _TestGroups]] = {}
    totals: dict[str, float] = {}
    for line in durations_report.splitlines():
        match = _DURATION_LINE.match(line)
        if match is None:
            continue
        seconds, node_id = float(match[1]), match[2]
        test, _, parameters = node_id.removesuffix("]").partition("[")
        path, _, name = test.partition("::")
        if path not in files:
            files[path] = _test_groups(ast.parse((root / path).read_bytes()), path)
        if name not in files[path]:
            raise ValueError(f"the sources hold no test {node_id}")
        unit = scheduling_unit(node_id, files[path][name].of(parameters))
        totals[unit] = totals.get(unit, 0.0) + seconds
    return {
        unit: round(total)
        for unit, total in totals.items()
        if round(total) >= threshold_seconds
    }


def render_weights(weights: Mapping[str, int], source: str) -> str:
    """Render the table heaviest first, so a reviewer reads the order it sets."""

    ordered = sorted(weights.items(), key=lambda entry: (-entry[1], entry[0]))
    lines = [
        "# Whole seconds each scheduling unit took in one final gate run: an",
        "# `xdist_group` name, or the node id of an undeclared test. The root",
        "# conftest dispatches the heaviest first under `--dist loadgroup`.",
        "# Regenerate from a final gate log with:",
        "#   uv run --no-sync python "
        "tools/perdura_development/scripts/validation/schedule_weights.py "
        "derive <final-gate log>",
        f"# Source: {source}",
        "",
        "[weights]",
    ]
    lines.extend(f"{_toml_key(unit)} = {seconds}" for unit, seconds in ordered)
    return "\n".join(lines) + "\n"


def _toml_key(unit: str) -> str:
    escaped = unit.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _main(argv: Sequence[str]) -> int:
    root = Path(__file__).resolve().parents[4]
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    derive = commands.add_parser(
        "derive", help="Rewrite the weight table from a final gate log."
    )
    derive.add_argument("log", type=Path)
    derive.add_argument(
        "--output",
        type=Path,
        default=root / WEIGHTS_FILE,
    )
    arguments = parser.parse_args(argv)
    log: Path = arguments.log
    output: Path = arguments.output
    weights = derive_weights(log.read_text(encoding="utf-8"), root)
    output.write_text(render_weights(weights, log.name), encoding="utf-8")
    print(f"wrote {len(weights)} weights to {output}", file=sys.stderr)
    return 0


__all__ = [
    "DERIVE_THRESHOLD_SECONDS",
    "WEIGHTS_FILE",
    "NodeList",
    "ScheduleWeights",
    "derive_weights",
    "heaviest_first",
    "load_node_list",
    "load_weights",
    "names_node",
    "priority_first",
    "render_weights",
    "scheduling_unit",
]


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
