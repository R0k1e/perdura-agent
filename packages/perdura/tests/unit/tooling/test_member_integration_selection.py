"""The integration shard selects files from the member's own contribution."""

import json
import tomllib
from pathlib import Path

import pytest
from git_command import git_output
from test_dependence import MAX_HOST_ASSEMBLY_MODULES, DependenceSelection
from test_gate import (
    DEFAULT_CONFIG,
    REPO_ROOT,
    ChangedGate,
    ChangedImpact,
    ChangedRequirement,
    app,
    member_integration_summary,
    select_member_integration,
)
from test_gate import TestGateManifest as GateManifest
from typer.testing import CliRunner

_HANDOFF = "tests/integration/test_handoff.py"
_CONTEXT = "tests/integration/test_context.py"
_MAILBOX = "tests/integration/test_mailbox.py"
_FILES = (_CONTEXT, _HANDOFF, _MAILBOX)
_CHANGED = ChangedGate(
    global_paths=("conftest.py",),
    source_roots=("src",),
    impacts=(
        ChangedImpact(
            name="shared-kernel",
            paths=("src/kernel",),
            requirement=ChangedRequirement.SUPPLEMENTAL,
        ),
    ),
)
_SYNTHETIC_MANIFEST = GateManifest.model_validate(
    tomllib.loads(DEFAULT_CONFIG.read_text(encoding="utf-8"))
).model_copy(update={"changed": _CHANGED})
_SOURCE = "packages/perdura/src/perdura"
_INTEGRATION = "packages/perdura/tests/integration"


def test_a_global_input_selects_every_file() -> None:
    selection = select_member_integration(
        REPO_ROOT, _SYNTHETIC_MANIFEST, ("conftest.py", _MAILBOX), _FILES
    )

    assert selection.files == _FILES
    assert selection.fallbacks == {"conftest.py": ("global_input",)}
    assert selection.changed_tests == (_MAILBOX,)


def test_docs_records_and_unowned_paths_have_no_integration_selection() -> None:
    selection = select_member_integration(
        REPO_ROOT,
        _SYNTHETIC_MANIFEST,
        (
            "docs/architecture.md",
            "/".join(("changes", "sent-file", "change.toml")),
            "src-other/contextual/source.py",
            "tests/integration/test_removed.py",
        ),
        _FILES,
    )

    assert selection.files == ()
    assert selection.fallbacks == {}
    assert selection.changed_tests == ()


_SUPPORT_FILES = {
    "src/product/__init__.py": "",
    "src/product/__main__.py": "from product.core import VALUE\n",
    "src/product/core.py": "VALUE = 1\n",
    "src/product/child.py": "VALUE = 2\n",
    "src/product/unused.py": "VALUE = 3\n",
    "apps/dashboard-web/src/Page.tsx": "export const page = 1\n",
    "tests/helpers/mail.py": "from product.core import VALUE\n",
    "tests/helpers/page.py": 'FLOW = "apps/dashboard-web/tests/flow.mjs"\n',
    "tests/integration/conftest.py": "",
    "tests/integration/mail/conftest.py": "",
    "tests/integration/mail/test_inbox.py": "from helpers.mail import VALUE\n",
    "tests/integration/mail/test_outbox.py": "def test_sent() -> None: ...\n",
    "tests/integration/run/test_command.py": 'COMMAND = ("python", "-m", "product")\n',
    "tests/integration/run/test_program.py": (
        'PROGRAM = """\\\nfrom product.child import VALUE\nprint(VALUE)\n"""\n'
    ),
    "tests/integration/ui/test_driver.py": "import playwright\n",
    "tests/integration/ui/test_flow.py": "from helpers.page import FLOW\n",
    "tests/unit/conftest.py": "",
}
_SUPPORT_TESTS = tuple(
    path
    for path in _SUPPORT_FILES
    if path.startswith("tests/integration/")
    if Path(path).name.startswith("test_")
)
_INBOX = "tests/integration/mail/test_inbox.py"
_OUTBOX = "tests/integration/mail/test_outbox.py"
_COMMAND = "tests/integration/run/test_command.py"
_PROGRAM = "tests/integration/run/test_program.py"


@pytest.fixture
def support_repository(tmp_path: Path) -> Path:
    """A committed tree whose tests reach product code through a helper."""
    for relative, text in _SUPPORT_FILES.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\npythonpath = ["src", "tests"]\n',
        encoding="utf-8",
    )
    git_output(tmp_path, "init", "--quiet")
    git_output(tmp_path, "add", "--all")
    tree = git_output(tmp_path, "write-tree").strip()
    commit = git_output(
        tmp_path,
        "-c",
        "user.name=Selection",
        "-c",
        "user.email=selection@example.invalid",
        "commit-tree",
        tree,
        "-m",
        "tree",
    ).strip()
    git_output(tmp_path, "update-ref", "HEAD", commit)
    return tmp_path


@pytest.mark.parametrize(
    ("changed", "selected"),
    (
        ("src/product/core.py", {_INBOX, _COMMAND}),
        ("src/product/__main__.py", {_COMMAND}),
        ("src/product/child.py", {_PROGRAM}),
        (
            "apps/dashboard-web/src/Page.tsx",
            {
                "tests/integration/ui/test_driver.py",
                "tests/integration/ui/test_flow.py",
            },
        ),
        ("tests/helpers/mail.py", {_INBOX}),
        ("tests/integration/mail/conftest.py", {_INBOX, _OUTBOX}),
        ("tests/integration/conftest.py", set(_SUPPORT_TESTS)),
        ("tests/unit/conftest.py", set()),
    ),
    ids=(
        "product",
        "module-launch",
        "child-program",
        "front-end",
        "helper",
        "directory-conftest",
        "integration-conftest",
        "unit",
    ),
)
def test_a_changed_path_selects_the_test_files_that_reach_it(
    support_repository: Path, changed: str, selected: set[str]
) -> None:
    manifest = _SYNTHETIC_MANIFEST.model_copy(
        update={"test_roots": ("tests",), "selection": DependenceSelection()}
    )
    selection = select_member_integration(
        support_repository, manifest, (changed,), _SUPPORT_TESTS
    )

    assert set(selection.files) == selected
    assert selection.fallbacks == {}


def test_a_source_no_test_reaches_selects_every_file(
    support_repository: Path,
) -> None:
    manifest = _SYNTHETIC_MANIFEST.model_copy(
        update={"test_roots": ("tests",), "selection": DependenceSelection()}
    )
    unused = "src/product/unused.py"
    selection = select_member_integration(
        support_repository, manifest, (unused,), _SUPPORT_TESTS
    )

    assert set(selection.files) == set(_SUPPORT_TESTS)
    assert selection.fallbacks == {unused: ("no_integration_import_reach",)}


def _replay(tmp_path: Path, paths: tuple[str, ...]) -> set[str]:
    contribution = tmp_path / "contribution.json"
    contribution.write_text(
        json.dumps({"schema_version": 1, "paths": paths}), encoding="utf-8"
    )
    result = CliRunner().invoke(
        app,
        [
            "signetum-check",
            "member-integration",
            "--validate-only",
            "--contribution-paths",
            str(contribution),
        ],
    )
    assert result.exit_code == 0, result.output
    return {
        line.removeprefix("selected_integration=")
        for line in result.output.splitlines()
        if line.startswith("selected_integration=")
    }


def test_dashboard_member_selects_transitive_contract_readers(tmp_path: Path) -> None:
    web = (
        "apps/dashboard-web/fixtures/transport.ts",
        "apps/dashboard-web/src/shell/AppShell.tsx",
        "apps/dashboard-web/tests/integration/agentChatColumnFlow.mjs",
    )
    browser_files = _replay(tmp_path, web)
    files = _replay(
        tmp_path,
        (
            *web,
            f"{_SOURCE}/contracts/dashboard/activity.py",
            f"{_SOURCE}/contracts/dashboard/inferences.py",
            f"{_SOURCE}/app/context_activity_queries.py",
            f"{_SOURCE}/app/context_dashboard_queries.py",
            f"{_SOURCE}/app/diagnostics_queries.py",
            f"{_SOURCE}/app/model_failure_view.py",
        ),
    )

    assert f"{_INTEGRATION}/api/test_dashboard_agent_chat_column.py" in browser_files
    assert (
        f"{_INTEGRATION}/runtime/test_plugin_authoring_approval_closure.py"
        in browser_files
    )
    assert browser_files <= files
    assert (
        f"{_INTEGRATION}/runtime/test_event_public_lifecycle.py"
        in files - browser_files
    )
    assert (
        f"{_INTEGRATION}/runtime/test_closed_context_reads.py" in files - browser_files
    )
    assert (
        f"{_INTEGRATION}/runtime/test_a_later_run_reads_its_context_namespace.py"
        not in files
    )


@pytest.mark.parametrize(
    ("paths", "previously_failed"),
    (
        (
            (
                f"{_SOURCE}/kernel/communication/messages.py",
                f"{_SOURCE}/kernel/context/work/publications.py",
            ),
            "runtime/test_personal_reads_idle_after_a_handoff.py",
        ),
        (
            ("packages/perdura-abi/src/perdura/abi/plugin/email.py",),
            "test_microsoft_mailbox_setup.py",
        ),
        (
            (f"{_SOURCE}/infra/runtime/instance_cache.py",),
            "runtime/test_a_later_run_reads_its_context_namespace.py",
        ),
    ),
    ids=("forwarded-handoff", "mailbox-setup", "runtime-cache-lease"),
)
def test_regression_inputs_select_previous_failures(
    tmp_path: Path, paths: tuple[str, ...], previously_failed: str
) -> None:
    assert f"{_INTEGRATION}/{previously_failed}" in _replay(tmp_path, paths)


_HOST_TREE_FILES = {
    "src/product/__init__.py": "",
    "src/product/leaf.py": "LEAF = 1\n",
    "src/product/only_host.py": "HOST_ONLY = 2\n",
    "src/product/unused.py": "UNUSED = 3\n",
    "src/product/host.py": (
        "from product.leaf import LEAF\nfrom product.only_host import HOST_ONLY\n"
    ),
    "tests/helpers/__init__.py": "HELPER_MARK = 1\n",
    "tests/helpers/host_harness.py": "from product.host import LEAF\n",
    "tests/helpers/leaf_helper.py": "from product.leaf import LEAF\n",
    "tests/integration/conftest.py": "from helpers.host_harness import LEAF\n",
    "tests/integration/test_direct.py": "from helpers.leaf_helper import LEAF\n",
    "tests/integration/test_unrelated.py": "def test_host() -> None: ...\n",
}
_HOST_TREE_TESTS = (
    "tests/integration/test_direct.py",
    "tests/integration/test_unrelated.py",
)
_HOST_BARRIERS = (
    "src/product/host.py",
    "tests/helpers/host_harness.py",
    "tests/integration/conftest.py",
)


def _commit_tree(root: Path, files: dict[str, str]) -> Path:
    for relative, text in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (root / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\npythonpath = ["src", "tests"]\n',
        encoding="utf-8",
    )
    git_output(root, "init", "--quiet")
    git_output(root, "add", "--all")
    tree = git_output(root, "write-tree").strip()
    commit = git_output(
        root,
        "-c",
        "user.name=Selection",
        "-c",
        "user.email=selection@example.invalid",
        "commit-tree",
        tree,
        "-m",
        "tree",
    ).strip()
    git_output(root, "update-ref", "HEAD", commit)
    return root


def test_reverse_reach_stops_at_host_assembly_modules(tmp_path: Path) -> None:
    repository = _commit_tree(tmp_path, _HOST_TREE_FILES)
    manifest = _SYNTHETIC_MANIFEST.model_copy(
        update={
            "test_roots": ("tests",),
            "selection": DependenceSelection(host_assembly_modules=_HOST_BARRIERS),
        }
    )

    leaf = select_member_integration(
        repository, manifest, ("src/product/leaf.py",), _HOST_TREE_TESTS
    )
    assert leaf.files == ("tests/integration/test_direct.py",)
    assert leaf.fallbacks == {}

    only_host = select_member_integration(
        repository, manifest, ("src/product/only_host.py",), _HOST_TREE_TESTS
    )
    assert only_host.files == ()
    assert only_host.fallbacks == {}

    unused = select_member_integration(
        repository, manifest, ("src/product/unused.py",), _HOST_TREE_TESTS
    )
    assert set(unused.files) == set(_HOST_TREE_TESTS)
    assert unused.fallbacks == {
        "src/product/unused.py": ("no_integration_import_reach",)
    }

    changed_host = select_member_integration(
        repository, manifest, ("src/product/host.py",), _HOST_TREE_TESTS
    )
    assert set(changed_host.files) == set(_HOST_TREE_TESTS)
    assert changed_host.fallbacks == {"src/product/host.py": ("host_assembly_input",)}

    changed_conftest = select_member_integration(
        repository, manifest, ("tests/integration/conftest.py",), _HOST_TREE_TESTS
    )
    assert set(changed_conftest.files) == set(_HOST_TREE_TESTS)
    assert changed_conftest.fallbacks == {
        "tests/integration/conftest.py": ("host_assembly_input",)
    }

    changed_test = select_member_integration(
        repository, manifest, ("tests/integration/test_unrelated.py",), _HOST_TREE_TESTS
    )
    assert changed_test.files == ("tests/integration/test_unrelated.py",)
    assert changed_test.fallbacks == {}


def test_helper_does_not_inherit_ancestor_conftest_edges(tmp_path: Path) -> None:
    files = {
        "src/product/__init__.py": "",
        "src/product/shared.py": "X = 1\n",
        "tests/conftest.py": "from helpers.shared import MARK\n",
        "tests/helpers/__init__.py": "",
        "tests/helpers/shared.py": "MARK = 1\n",
        "tests/helpers/leaf.py": "from product.shared import X\n",
        "tests/integration/test_uses_leaf.py": "from helpers.leaf import X\n",
        "tests/integration/test_plain.py": "def test_plain() -> None: ...\n",
    }
    repository = _commit_tree(tmp_path, files)
    tests = (
        "tests/integration/test_uses_leaf.py",
        "tests/integration/test_plain.py",
    )
    manifest = _SYNTHETIC_MANIFEST.model_copy(
        update={
            "test_roots": ("tests",),
            "selection": DependenceSelection(
                host_assembly_modules=("tests/conftest.py",)
            ),
        }
    )

    selection = select_member_integration(
        repository, manifest, ("src/product/shared.py",), tests
    )

    assert selection.files == ("tests/integration/test_uses_leaf.py",)
    assert selection.fallbacks == {}


def test_declared_host_assembly_modules_are_real_and_small(tmp_path: Path) -> None:
    manifest = GateManifest.model_validate(
        tomllib.loads(DEFAULT_CONFIG.read_text(encoding="utf-8"))
    )
    modules = manifest.selection.host_assembly_modules

    assert modules
    assert len(modules) <= MAX_HOST_ASSEMBLY_MODULES
    assert len(modules) == len(set(modules))
    for module in modules:
        assert module.endswith(".py")
        assert (REPO_ROOT / module).is_file()

    repository = _commit_tree(tmp_path, _HOST_TREE_FILES)
    missing_manifest = _SYNTHETIC_MANIFEST.model_copy(
        update={
            "test_roots": ("tests",),
            "selection": DependenceSelection(
                host_assembly_modules=("src/product/does_not_exist.py",)
            ),
        }
    )
    missing_result = select_member_integration(
        repository, missing_manifest, ("src/product/leaf.py",), _HOST_TREE_TESTS
    )
    assert set(missing_result.files) == set(_HOST_TREE_TESTS)
    assert missing_result.fallbacks == {
        "src/product/leaf.py": ("graph_failure:ValueError",)
    }

    oversized_modules = tuple(
        f"src/product/m{index}.py" for index in range(MAX_HOST_ASSEMBLY_MODULES + 1)
    )
    oversized_manifest = _SYNTHETIC_MANIFEST.model_copy(
        update={
            "test_roots": ("tests",),
            "selection": DependenceSelection(host_assembly_modules=oversized_modules),
        }
    )
    oversized_result = select_member_integration(
        repository, oversized_manifest, ("src/product/leaf.py",), _HOST_TREE_TESTS
    )
    assert set(oversized_result.files) == set(_HOST_TREE_TESTS)
    assert oversized_result.fallbacks == {
        "src/product/leaf.py": ("graph_failure:ValueError",)
    }


@pytest.mark.parametrize(
    "path",
    (
        "tools/perdura_development/scripts/validation/test_gate.py",
        "tools/perdura_development/scripts/validation/test_dependence.py",
        "tools/perdura_development/config/test-gates.toml",
        f"{_SOURCE}/bootstrap/application_host.py",
        "packages/perdura/tests/integration/conftest.py",
    ),
    ids=(
        "test-gate",
        "test-dependence",
        "test-gates-toml",
        "application-host",
        "integration-conftest",
    ),
)
def test_gate_and_assembling_modules_select_every_integration_file(
    tmp_path: Path, path: str
) -> None:
    complete = _replay(tmp_path, ("conftest.py",))
    assert _replay(tmp_path, (path,)) == complete


def test_member_integration_prints_ran_count_and_batch_runs_all(
    tmp_path: Path,
) -> None:
    total = len(_replay(tmp_path, ("conftest.py",)))

    assert (
        member_integration_summary(1, total)
        == f"member ran 1 of {total} integration files; the batch runs all {total}"
    )

    docs = tmp_path / "docs.json"
    docs.write_text(
        json.dumps({"schema_version": 1, "paths": ["docs/architecture.md"]}),
        encoding="utf-8",
    )
    empty = CliRunner().invoke(
        app,
        [
            "signetum-check",
            "member-integration",
            "--validate-only",
            "--contribution-paths",
            str(docs),
        ],
    )
    assert empty.exit_code == 0, empty.output
    assert (
        f"member ran 0 of {total} integration files; the batch runs all {total}"
        in empty.output.splitlines()
    )

    single_test = f"{_INTEGRATION}/runtime/test_closed_context_reads.py"
    one = tmp_path / "one.json"
    one.write_text(
        json.dumps({"schema_version": 1, "paths": [single_test]}),
        encoding="utf-8",
    )
    validated = CliRunner().invoke(
        app,
        [
            "signetum-check",
            "member-integration",
            "--validate-only",
            "--contribution-paths",
            str(one),
        ],
    )
    assert validated.exit_code == 0, validated.output
    assert (
        f"member would run 1 of {total} integration files; the batch runs all {total}"
        in validated.output.splitlines()
    )
