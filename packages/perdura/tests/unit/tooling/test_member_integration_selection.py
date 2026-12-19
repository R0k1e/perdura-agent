"""The integration shard selects files from the member's own contribution."""

import json
import tomllib
from pathlib import Path

import pytest
from git_command import git_output
from test_dependence import DependenceSelection
from test_gate import (
    DEFAULT_CONFIG,
    REPO_ROOT,
    ChangedGate,
    ChangedImpact,
    ChangedRequirement,
    app,
    select_member_integration,
)
from test_gate import TestGateManifest as GateManifest
from typer.testing import CliRunner

_HANDOFF = "tests/integration/test_handoff.py"
_CONTEXT = "tests/integration/test_context.py"
_MESSAGE = "tests/integration/test_message.py"
_MAILBOX = "tests/integration/test_mailbox.py"
_MAILBOX_RESTART = "tests/integration/test_mailbox_restart.py"
_OWNERS = {
    _HANDOFF: "context",
    _CONTEXT: "context",
    _MESSAGE: "messaging",
    _MAILBOX: "mailbox",
    _MAILBOX_RESTART: "mailbox",
}
_FAMILIES = frozenset(_OWNERS.values())
_CHANGED = ChangedGate(
    global_paths=("conftest.py",),
    source_roots=("src",),
    impacts=(
        ChangedImpact(
            name="shared-kernel",
            paths=("src/kernel",),
            requirement=ChangedRequirement.SUPPLEMENTAL,
        ),
        ChangedImpact(
            name="context-handoff",
            paths=("src/kernel/communication/send.py", "src/context"),
            families=("context",),
            requirement=ChangedRequirement.SUPPLEMENTAL,
        ),
        ChangedImpact(
            name="messaging",
            paths=("src/kernel/communication",),
            families=("messaging",),
            requirement=ChangedRequirement.SUPPLEMENTAL,
        ),
    ),
)
_SYNTHETIC_MANIFEST = GateManifest.model_validate(
    tomllib.loads(DEFAULT_CONFIG.read_text(encoding="utf-8"))
).model_copy(update={"changed": _CHANGED})
_SOURCE = "packages/perdura/src/perdura"
_INTEGRATION = "packages/perdura/tests/integration"


def test_sent_file_change_selects_handoff_and_messaging_plus_changed_test() -> None:
    send = "src/kernel/communication/send.py"
    context = "src/context/lifecycle.py"
    selection = select_member_integration(
        REPO_ROOT,
        _SYNTHETIC_MANIFEST,
        (send, context, _MAILBOX, _HANDOFF),
        _FAMILIES,
        _OWNERS,
    )

    assert set(selection.files) == {_HANDOFF, _CONTEXT, _MESSAGE, _MAILBOX}
    assert selection.family_paths == {"context": (context, send), "messaging": (send,)}
    assert set(selection.changed_tests) == {_HANDOFF, _MAILBOX}
    assert selection.fallbacks == {}


@pytest.mark.parametrize(
    ("path", "reason"),
    (
        ("src/kernel/options.toml", "no_static_import_for_data"),
        ("conftest.py", "global_input"),
    ),
)
def test_cross_cutting_path_without_family_ownership_selects_every_family(
    path: str,
    reason: str,
) -> None:
    send = "src/kernel/communication/send.py"
    selection = select_member_integration(
        REPO_ROOT, _SYNTHETIC_MANIFEST, (send, path), _FAMILIES, _OWNERS
    )

    assert set(selection.files) == set(_OWNERS)
    assert selection.fallbacks == {path: (reason,)}
    assert set(selection.family_paths) == _FAMILIES
    assert all(path in reasons for reasons in selection.family_paths.values())
    assert selection.family_paths["mailbox"] == (path,)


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
        _FAMILIES,
        _OWNERS,
    )

    assert selection.files == ()
    assert selection.family_paths == {}
    assert selection.fallbacks == {}
    assert selection.changed_tests == ()


_SUPPORT_FILES = {
    "src/product/core.py": "VALUE = 1\n",
    "tests/helpers/mail.py": "from product.core import VALUE\n",
    "tests/integration/conftest.py": "",
    "tests/integration/mail/conftest.py": "",
    "tests/integration/mail/test_inbox.py": "from helpers.mail import VALUE\n",
    "tests/integration/mail/test_outbox.py": "def test_sent() -> None: ...\n",
    "tests/integration/files/test_upload.py": "def test_upload() -> None: ...\n",
    "tests/unit/conftest.py": "",
}
_SUPPORT_OWNERS = {
    "tests/integration/mail/test_inbox.py": "mailbox",
    "tests/integration/mail/test_outbox.py": "mailbox",
    "tests/integration/files/test_upload.py": "files",
}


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
        ("src/product/core.py", {"tests/integration/mail/test_inbox.py"}),
        ("tests/helpers/mail.py", {"tests/integration/mail/test_inbox.py"}),
        (
            "tests/integration/mail/conftest.py",
            {
                "tests/integration/mail/test_inbox.py",
                "tests/integration/mail/test_outbox.py",
            },
        ),
        ("tests/integration/conftest.py", set(_SUPPORT_OWNERS)),
        ("tests/unit/conftest.py", set()),
    ),
    ids=("product", "helper", "family-conftest", "integration-conftest", "unit"),
)
def test_changed_support_selects_the_test_files_that_reach_it(
    support_repository: Path, changed: str, selected: set[str]
) -> None:
    manifest = _SYNTHETIC_MANIFEST.model_copy(
        update={"test_roots": ("tests",), "selection": DependenceSelection()}
    )
    selection = select_member_integration(
        support_repository,
        manifest,
        (changed,),
        frozenset(_SUPPORT_OWNERS.values()),
        _SUPPORT_OWNERS,
    )

    assert set(selection.files) == selected
    assert selection.family_paths == {}
    assert selection.fallbacks == {}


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
            f"{_SOURCE}/app/context_activity_use_cases.py",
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
