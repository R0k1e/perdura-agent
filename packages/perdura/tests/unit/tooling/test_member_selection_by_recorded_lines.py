"""The member integration shard selects by the lines its tests executed."""

from __future__ import annotations

import json
import subprocess
import sys
import sysconfig
import tomllib
from pathlib import Path

import pytest
from helpers.subprocess_environment import subprocess_environment
from test_execution_record import (
    install_child_hook,
    publish_line_record,
    record_path,
    remove_child_hook,
    select_by_lines,
)
from test_gate import (
    DEFAULT_CONFIG,
    REPO_ROOT,
    ChangedGate,
    ChangedImpact,
    ChangedRequirement,
    select_member_integration_by_lines,
)
from test_gate import TestGateManifest as GateManifest
from test_impact import LINES_DIR_ENV

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_MODULE = "src/pkg/mod.py"
_SOURCE = '''"""A module."""

LIMIT = 3


def first(value):
    total = value + 1
    total = total * 2
    return total


def second(value):
    doubled = value * 2
    return doubled + LIMIT
'''
_TEST_FIRST = "tests/test_first.py"
_TEST_SECOND = "tests/test_second.py"
_TEST_IMPORT = "tests/test_import.py"
_ROOTS = ("src",)
_WORKER = 4242


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Build the record and member history in the test's disposable Git repository.",
)
def _git(root: Path, *arguments: str) -> str:
    return subprocess.run(  # noqa: S603  # nosec B603 - fixed test commands
        ("git", "-C", str(root), *arguments),  # nosec B607 - Git from the test toolchain
        env=subprocess_environment(),
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _commit(root: Path, files: dict[str, str], message: str) -> str:
    for path, text in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD").strip()


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    root = tmp_path / "repository"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "selection@example.invalid")
    _git(root, "config", "user.name", "Selection")
    _git(root, "config", "commit.gpgsign", "false")
    return root


def _publish(root: Path, observations: Path, children: Path) -> None:
    commit = _git(root, "rev-parse", "HEAD").strip()
    published = publish_line_record(
        root, observations, children, record_path(root, commit)
    )
    assert published is not None


def _observe(
    root: Path,
    executed: dict[str, list[int]],
    *,
    children: Path | None = None,
    timeline: list[list[object]] | None = None,
    samples: list[list[object]] | None = None,
    **extra: object,
) -> None:
    """Publish one worker's observation: per test file, the module lines it ran."""
    observations = root.parent / "observations"
    observations.mkdir(exist_ok=True)
    document = {
        "schema_version": 2,
        "unavailable": None,
        "sources": [_MODULE, "src/pkg/data.txt"],
        "files": {
            test: {"0": [value for line in lines for value in (line, line)]}
            for test, lines in executed.items()
        },
        "reads": extra.get("reads", {}),
        "outside": extra.get("outside", {}),
        "outside_reads": extra.get("outside_reads", []),
        "opaque": extra.get("opaque", []),
        "worker": _WORKER,
        "timeline": timeline or [],
        "samples": samples or [],
        "spawned": [],
    }
    (observations / "lines-1.json").write_text(json.dumps(document), encoding="utf-8")
    directory = children or root.parent / "children"
    directory.mkdir(exist_ok=True)
    _publish(root, observations, directory)


# first() body is lines 7-9, second() body lines 13-14, module lines 1, 3, 6, 12.
_EXECUTED = {
    _TEST_FIRST: [7, 8, 9],
    _TEST_SECOND: [13, 14],
    _TEST_IMPORT: [1, 3, 6, 12],
}


def _recorded(repository: Path, **extra: object) -> str:
    base = _commit(
        repository, {_MODULE: _SOURCE, "src/pkg/data.txt": "one\n"}, "record"
    )
    _observe(repository, _EXECUTED, **extra)
    return base


def _select(repository: Path, base: str, paths: tuple[str, ...]):
    head = _git(repository, "rev-parse", "HEAD").strip()
    return select_by_lines(repository, base, head, paths, _ROOTS)


def test_a_changed_function_line_selects_the_files_that_executed_it(
    repository: Path,
) -> None:
    base = _recorded(repository)
    _commit(repository, {_MODULE: _SOURCE.replace("value * 2", "value * 3")}, "member")

    selection = _select(repository, base, (_MODULE,))

    assert selection.record == base
    assert selection.selected == {_MODULE: (_TEST_SECOND,)}
    assert selection.fallbacks == {}


def test_a_deleted_line_selects_the_files_that_executed_its_neighbours(
    repository: Path,
) -> None:
    base = _recorded(repository)
    _commit(
        repository,
        {_MODULE: _SOURCE.replace("    total = total * 2\n", "")},
        "member",
    )

    selection = _select(repository, base, (_MODULE,))

    assert selection.selected == {_MODULE: (_TEST_FIRST,)}


def test_a_new_function_selects_the_executors_of_module_lines(
    repository: Path,
) -> None:
    base = _recorded(repository)
    _commit(
        repository,
        {_MODULE: _SOURCE + "\n\ndef third(value):\n    return value\n"},
        "member",
    )

    selection = _select(repository, base, (_MODULE,))

    assert selection.selected == {_MODULE: (_TEST_IMPORT,)}


def test_a_change_since_the_record_is_mapped_through_git_lines(
    repository: Path,
) -> None:
    _recorded(repository)
    # Another change above `second` moves its lines down by two.
    shifted = _SOURCE.replace('"""A module."""\n', '"""A module."""\n\nOTHER = 1\n')
    base = _commit(repository, {_MODULE: shifted}, "batch")
    _commit(repository, {_MODULE: shifted.replace("value * 2", "value * 3")}, "member")

    selection = _select(repository, base, (_MODULE,))

    assert selection.selected == {_MODULE: (_TEST_SECOND,)}


@pytest.mark.parametrize(
    ("member", "reason"),
    (
        (
            _SOURCE.replace("def first(value):", "@staticmethod\ndef first(value):"),
            "decorator_change",
        ),
        (
            _SOURCE.replace("    doubled = value * 2\n", "    doubled = value\n"),
            "changed_since_record",
        ),
    ),
    ids=("decorator", "overlapping-batch-change"),
)
def test_unmappable_changes_fall_back_to_import_selection(
    repository: Path, member: str, reason: str
) -> None:
    _recorded(repository)
    base = _commit(
        repository,
        {_MODULE: _SOURCE.replace("doubled + LIMIT", "doubled - LIMIT")},
        "batch",
    )
    _commit(
        repository,
        {_MODULE: member.replace("doubled + LIMIT", "doubled - LIMIT")},
        "member",
    )

    selection = _select(repository, base, (_MODULE,))

    assert selection.selected == {}
    assert selection.fallbacks == {_MODULE: reason}


def test_a_line_no_test_executed_falls_back(repository: Path) -> None:
    base = _commit(repository, {_MODULE: _SOURCE}, "record")
    _observe(repository, {_TEST_FIRST: [7, 8, 9]})
    _commit(repository, {_MODULE: _SOURCE.replace("value * 2", "value * 3")}, "member")

    selection = _select(repository, base, (_MODULE,))

    assert selection.fallbacks == {_MODULE: "no_recorded_execution"}


def test_a_line_that_ran_outside_every_test_falls_back(repository: Path) -> None:
    base = _recorded(repository, outside={"0": [13, 13]})
    _commit(repository, {_MODULE: _SOURCE.replace("value * 2", "value * 3")}, "member")

    selection = _select(repository, base, (_MODULE,))

    assert selection.fallbacks == {_MODULE: "executed_outside_a_test"}


def test_a_changed_data_file_selects_the_files_that_opened_it(
    repository: Path,
) -> None:
    base = _recorded(repository, reads={_TEST_FIRST: [1]})
    _commit(repository, {"src/pkg/data.txt": "two\n"}, "member")

    selection = _select(repository, base, ("src/pkg/data.txt",))

    assert selection.selected == {"src/pkg/data.txt": (_TEST_FIRST,)}


def test_without_a_record_every_path_falls_back(repository: Path) -> None:
    base = _commit(repository, {_MODULE: _SOURCE}, "base")
    _commit(repository, {_MODULE: _SOURCE.replace("value * 2", "value * 3")}, "member")

    selection = _select(repository, base, (_MODULE,))

    assert selection.record is None
    assert selection.fallbacks == {_MODULE: "no_execution_record"}


def test_a_record_for_other_test_inputs_is_stale(repository: Path) -> None:
    base = _recorded(repository)
    _commit(
        repository,
        {
            _MODULE: _SOURCE.replace("value * 2", "value * 3"),
            "conftest.py": "# changed test behaviour\n",
        },
        "member",
    )

    selection = _select(repository, base, (_MODULE,))

    assert selection.record is None
    assert selection.fallbacks == {_MODULE: f"stale_execution_record:{base}"}


@pytest.mark.parametrize(
    ("member", "selected"),
    (
        (
            _SOURCE.replace("LIMIT = 3", "LIMIT = 4"),
            (_TEST_FIRST, _TEST_IMPORT, _TEST_SECOND),
        ),
        (_SOURCE.replace('"""A module."""\n', '"""A module."""\n\nimport os\n'), ()),
    ),
    ids=("module-constant", "import"),
)
def test_a_module_level_change_selects_the_module_executors(
    repository: Path, member: str, selected: tuple[str, ...]
) -> None:
    base = _recorded(repository)
    _commit(repository, {_MODULE: member}, "member")

    selection = _select(repository, base, (_MODULE,))

    assert selection.selected == {_MODULE: selected}


def _child_file(
    repository: Path, children: Path, pid: int, started: float, lines: list[int]
) -> None:
    """What `test_line_child` writes for one product process of the worker."""
    digest = "0" * 64
    header = {
        "pid": pid,
        "ancestors": [pid - 1, _WORKER, 1000],
        "started": started,
        "unavailable": None,
    }
    records = [
        f"H {json.dumps(header)}",
        f"F 0 {digest} {repository.resolve() / _MODULE}",
        *(f"L 0 {line}" for line in lines),
    ]
    (children / f"c-{pid}-1.lines").write_bytes(
        ("\n".join(records) + "\n").encode() + b"\0" * 64
    )


def test_a_product_process_counts_for_every_test_that_ran_while_it_lived(
    repository: Path,
) -> None:
    """A process started in one test and alive at the next test's start serves
    both; a test after the sample that no longer saw it does not."""
    base = _commit(repository, {_MODULE: _SOURCE}, "record")
    children = repository.parent / "children"
    children.mkdir()
    _child_file(repository, children, 7001, started=10.5, lines=[13, 14])
    _observe(
        repository,
        {},
        children=children,
        timeline=[
            [_TEST_FIRST, 10.0, 11.0],
            [_TEST_SECOND, 11.0, 12.0],
            [_TEST_IMPORT, 13.0, 14.0],
        ],
        samples=[
            [10.0, []],
            [11.0, [[7001, 10.4]]],
            [11.0, [[7001, 10.4]]],
            [12.0, []],
            [13.0, []],
            [14.0, []],
        ],
    )
    _commit(repository, {_MODULE: _SOURCE.replace("value * 2", "value * 3")}, "member")

    selection = _select(repository, base, (_MODULE,))

    assert selection.selected == {_MODULE: (_TEST_FIRST, _TEST_SECOND)}


_TEST_CHILD = "tests/test_child.py"
_TEST_COPY = "tests/test_copy.py"
_TEST_UNTRACED = "tests/test_untraced.py"


def _hooked_environment(root: Path) -> tuple[Path, Path]:
    """An environment of its own over the base interpreter, reaching the
    prepared packages, so the start hook never touches the shared one."""
    base = Path(sys.executable).resolve()
    environment = root / ".venv"
    python = environment / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.symlink_to(base)
    (environment / "pyvenv.cfg").write_text(
        f"home = {base.parent}\ninclude-system-site-packages = false\n",
        encoding="utf-8",
    )
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    site = environment / "lib" / version / "site-packages"
    site.mkdir(parents=True)
    prepared = sysconfig.get_paths()["purelib"]
    (site / "prepared.pth").write_text(
        f"import site; site.addsitedir({prepared!r})\n", encoding="utf-8"
    )
    return python, site


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Run pytest with the line collector over a disposable project whose tests start child processes.",
)
def test_lines_a_test_runs_in_a_child_process_or_a_copy_select_it(
    repository: Path,
) -> None:
    validation = REPO_ROOT / "tools/perdura_development/scripts/validation"
    files = {
        _MODULE: _SOURCE,
        "src/pkg/__init__.py": "",
        ".gitignore": "__pycache__/\n.venv/\nbin/\n",
        "pytest.ini": "[pytest]\npythonpath = src\n",
        "conftest.py": (
            "import sys\n"
            f"sys.path.insert(0, {str(validation)!r})\n"
            "import test_impact_collector\n\n\n"
            "def pytest_configure(config):\n"
            "    test_impact_collector.register(config)\n"
        ),
        # second() runs only in a child interpreter this test starts, with an
        # environment that names no observer.
        _TEST_CHILD: (
            "import subprocess\nimport sys\n\n\n"
            "def test_child():\n"
            "    subprocess.run(\n"
            "        [sys.executable, '-c',\n"
            "         'from pkg.mod import second; assert second(1) == 5'],\n"
            "        env={'PYTHONPATH': 'src'}, check=True)\n"
        ),
        # first() runs only from a copy outside the repository, as a Plugin's
        # cache entry runs its source.
        _TEST_COPY: (
            "import importlib.util\nimport shutil\nfrom pathlib import Path\n\n\n"
            "def test_copy(tmp_path):\n"
            "    copy = tmp_path / 'mod.py'\n"
            "    shutil.copyfile(Path('src/pkg/mod.py'), copy)\n"
            "    spec = importlib.util.spec_from_file_location('copied', copy)\n"
            "    module = importlib.util.module_from_spec(spec)\n"
            "    spec.loader.exec_module(module)\n"
            "    assert module.first(1) == 4\n"
        ),
        # A repository interpreter outside the hooked environment loads no
        # observer.
        _TEST_UNTRACED: (
            "import subprocess\n\n\n"
            "def test_untraced():\n"
            "    subprocess.run(['bin/python3', '-c', 'pass'], env={}, check=True)\n"
        ),
    }
    base = _commit(repository, files, "record")
    python, site = _hooked_environment(repository)
    (repository / "bin").mkdir()
    (repository / "bin" / "python3").symlink_to(Path(sys.executable).resolve())
    observations = repository.parent / "observed"
    children = repository.parent / "children"
    install_child_hook(site, children)
    try:
        run = subprocess.run(  # noqa: S603  # nosec B603 - fixed test command
            (str(python), "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"),
            cwd=repository,
            env=subprocess_environment(**{LINES_DIR_ENV: str(observations)}),
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        remove_child_hook(site)
    assert run.returncode == 0, run.stdout + run.stderr
    _publish(repository, observations, children)
    _commit(
        repository,
        {
            _MODULE: _SOURCE.replace("value * 2", "value * 3").replace(
                "total * 2", "total * 4"
            )
        },
        "member",
    )

    selection = _select(repository, base, (_MODULE,))

    assert selection.selected == {_MODULE: (_TEST_CHILD, _TEST_COPY)}
    assert selection.opaque == (_TEST_UNTRACED,)


_ENTRY = "src/sandbox/entry.py"
_TOOL = "src/pkg/tool.py"


def _member_repository(repository: Path) -> tuple[str, str, GateManifest]:
    """A recorded tree whose sandbox entry imports one of its modules."""
    base = _commit(
        repository,
        {
            _MODULE: _SOURCE,
            _TOOL: "def run(value):\n    return value\n",
            _ENTRY: "from pkg.tool import run\n",
            "tests/test_tool.py": "from pkg.tool import run\n",
            "pyproject.toml": (
                "[tool.perdura.python-paths]\n"
                'source = ["src"]\ntest = ["tests"]\ntooling = []\n'
            ),
        },
        "record",
    )
    _observe(repository, {**_EXECUTED, "tests/test_tool.py": []})
    head = _commit(
        repository,
        {
            _MODULE: _SOURCE.replace("value * 2", "value * 3"),
            _TOOL: "def run(value):\n    return value + 1\n",
        },
        "member",
    )
    manifest = GateManifest.model_validate(
        tomllib.loads(DEFAULT_CONFIG.read_text(encoding="utf-8"))
    )
    manifest = manifest.model_copy(
        update={
            "test_roots": ("tests",),
            "changed": ChangedGate(
                global_paths=(),
                source_roots=("src",),
                impacts=(
                    ChangedImpact(
                        name="other",
                        paths=("other",),
                        requirement=ChangedRequirement.SUPPLEMENTAL,
                    ),
                ),
            ),
            "selection": manifest.selection.model_copy(
                update={
                    "sandbox_entries": (_ENTRY,),
                    "dynamic_loaders": (),
                    "import_roots": (),
                }
            ),
        }
    )
    return base, head, manifest


def test_a_module_the_sandbox_loads_and_absent_files_follow_imports(
    repository: Path,
) -> None:
    base, head, manifest = _member_repository(repository)
    added = "tests/test_added.py"
    owners = {test: "family" for test in (*_EXECUTED, added, "tests/test_tool.py")}

    selection = select_member_integration_by_lines(
        repository,
        manifest,
        (_MODULE, _TOOL),
        frozenset({"family"}),
        owners,
        base,
        head,
    )

    assert selection.lines.selected == {_MODULE: (_TEST_SECOND,)}
    assert selection.lines.fallbacks == {_TOOL: "sandbox_module"}
    assert selection.imports.reached == {_TOOL: ("tests/test_tool.py",)}
    assert set(selection.files) == {_TEST_SECOND, added, "tests/test_tool.py"}


def test_a_missing_record_selects_by_imports_alone(repository: Path) -> None:
    base, head, manifest = _member_repository(repository)
    record_path(repository, base).unlink()
    owners = {test: "family" for test in (*_EXECUTED, "tests/test_tool.py")}

    selection = select_member_integration_by_lines(
        repository, manifest, (_MODULE,), frozenset({"family"}), owners, base, head
    )

    assert selection.lines.record is None
    assert selection.lines.fallbacks == {_MODULE: "no_execution_record"}
    assert selection.files == selection.imports.files
    assert selection.unrecorded == ()


def test_a_declared_family_keeps_its_files_and_adds_what_the_lines_select(
    repository: Path,
) -> None:
    base, head, manifest = _member_repository(repository)
    declared = "tests/test_declared.py"
    manifest = manifest.model_copy(
        update={
            "changed": manifest.changed.model_copy(
                update={
                    "impacts": (
                        ChangedImpact(
                            name="module",
                            paths=(_MODULE,),
                            families=("declared",),
                            requirement=ChangedRequirement.SUPPLEMENTAL,
                        ),
                    )
                }
            )
        }
    )
    owners = {
        **{test: "family" for test in (*_EXECUTED, "tests/test_tool.py")},
        declared: "declared",
    }

    selection = select_member_integration_by_lines(
        repository,
        manifest,
        (_MODULE,),
        frozenset({"family", "declared"}),
        owners,
        base,
        head,
    )

    assert selection.lines.selected == {_MODULE: (_TEST_SECOND,)}
    assert selection.imports.family_paths == {"declared": (_MODULE,)}
    assert set(selection.files) == {_TEST_SECOND, declared}


def test_a_file_whose_run_failed_runs_with_every_line_selection(
    repository: Path,
) -> None:
    base = _commit(repository, {_MODULE: _SOURCE}, "record")
    observations = repository.parent / "observations"
    children = repository.parent / "children"
    _observe(repository, _EXECUTED)
    published = publish_line_record(
        repository,
        observations,
        children,
        record_path(repository, base),
        opaque=frozenset({_TEST_FIRST}),
    )
    assert published is not None
    _commit(repository, {_MODULE: _SOURCE.replace("value * 2", "value * 3")}, "member")

    selection = _select(repository, base, (_MODULE,))

    assert selection.selected == {_MODULE: (_TEST_SECOND,)}
    assert selection.opaque == (_TEST_FIRST,)
