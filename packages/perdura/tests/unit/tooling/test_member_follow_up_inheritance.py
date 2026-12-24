"""A follow-up after a passing member phase reruns only what its paths select."""

import tomllib
from pathlib import Path

import pytest
from git_command import git_output
from pass_records import record_pass
from test_dependence import DependenceSelection
from test_gate import (
    DEFAULT_CONFIG,
    ChangedGate,
    ChangedImpact,
    ChangedRequirement,
    paths_since_pass,
    select_member_frontend,
    select_member_integration,
)
from test_gate import TestGateManifest as GateManifest

_INTEGRATION = "member-integration"
_FRONTEND = "member-frontend"
_CORE = "src/product/core.py"
_INBOX = "tests/integration/mail/test_inbox.py"
_OUTBOX = "tests/integration/mail/test_outbox.py"
_UPLOAD = "tests/integration/files/test_upload.py"
_OWNERS = {_INBOX: "mailbox", _OUTBOX: "mailbox", _UPLOAD: "files"}
_BADGE = "apps/dashboard-web/src/primitives/Badge.tsx"
_BADGE_TEST = "apps/dashboard-web/src/primitives/Badge.test.tsx"
_TREE = {
    _CORE: "VALUE = 1\n",
    _INBOX: "from product.core import VALUE\n",
    _OUTBOX: "def test_sent() -> None: ...\n",
    _UPLOAD: "def test_upload() -> None: ...\n",
    _BADGE: "export const Badge = 1;\n",
    _BADGE_TEST: 'import { Badge } from "./Badge";\n',
    "pyproject.toml": '[tool.pytest.ini_options]\npythonpath = ["src", "tests"]\n',
}
_MANIFEST = GateManifest.model_validate(
    tomllib.loads(DEFAULT_CONFIG.read_text(encoding="utf-8"))
).model_copy(
    update={
        "changed": ChangedGate(
            global_paths=(),
            source_roots=("src",),
            impacts=(
                ChangedImpact(
                    name="unrelated",
                    paths=("src/other",),
                    requirement=ChangedRequirement.SUPPLEMENTAL,
                ),
            ),
        ),
        "test_roots": ("tests",),
        "selection": DependenceSelection(),
    }
)


def _commit(repository: Path, changes: dict[str, str]) -> str:
    for relative, text in changes.items():
        path = repository / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git_output(repository, "add", "--all")
    git_output(
        repository,
        "-c",
        "user.name=Inheritance",
        "-c",
        "user.email=inheritance@example.invalid",
        "commit",
        "--quiet",
        "--no-verify",
        "-m",
        "step",
    )
    return git_output(repository, "rev-parse", "HEAD").strip()


@pytest.fixture
def member(tmp_path: Path) -> tuple[Path, str]:
    """A base commit and a member commit changing a source and a test."""
    git_output(tmp_path, "init", "--quiet")
    base = _commit(tmp_path, _TREE)
    _commit(
        tmp_path,
        {
            _CORE: "VALUE = 2\n",
            _UPLOAD: "def test_upload() -> None: assert True\n",
            _BADGE: "export const Badge = 2;\n",
        },
    )
    return tmp_path, base


def _contribution(repository: Path, base: str) -> tuple[str, ...]:
    listed = git_output(repository, "diff", "--name-only", base, "HEAD")
    return tuple(sorted(line for line in listed.splitlines() if line))


def _integration_files(repository: Path, paths: tuple[str, ...]) -> set[str]:
    selection = select_member_integration(
        repository, _MANIFEST, paths, frozenset(_OWNERS.values()), _OWNERS
    )
    return set(selection.files)


def test_follow_up_touching_one_test_reruns_that_file_only(
    member: tuple[Path, str],
) -> None:
    repository, base = member
    record_pass(repository, _INTEGRATION, base)
    passed = git_output(repository, "rev-parse", "HEAD").strip()
    _commit(repository, {_OUTBOX: "def test_sent() -> None: assert True\n"})
    contribution = _contribution(repository, base)

    last_pass, since = paths_since_pass(repository, _INTEGRATION, base, contribution)
    rerun = _integration_files(repository, since)
    whole = _integration_files(repository, contribution)

    assert last_pass == passed
    assert since == (_OUTBOX,)
    assert rerun == {_OUTBOX}
    assert whole - rerun == {_INBOX, _UPLOAD}


def test_follow_up_after_a_failed_run_reruns_what_that_run_owed(
    member: tuple[Path, str],
) -> None:
    repository, base = member
    record_pass(repository, _INTEGRATION, base)
    # This commit's run failed, so it recorded no pass.
    _commit(repository, {_CORE: "VALUE = 3\n"})
    _commit(repository, {_OUTBOX: "def test_sent() -> None: assert True\n"})

    _last_pass, since = paths_since_pass(
        repository, _INTEGRATION, base, _contribution(repository, base)
    )

    assert since == (_CORE, _OUTBOX)
    assert _integration_files(repository, since) == {_INBOX, _OUTBOX}


def test_without_a_pass_on_this_base_the_whole_contribution_is_owed(
    member: tuple[Path, str],
) -> None:
    repository, base = member
    member_commit = git_output(repository, "rev-parse", "HEAD").strip()
    record_pass(repository, _INTEGRATION, member_commit)
    _commit(repository, {_OUTBOX: "def test_sent() -> None: assert True\n"})
    contribution = _contribution(repository, base)

    for record_base in (base, ""):
        last_pass, since = paths_since_pass(
            repository, _INTEGRATION, record_base, contribution
        )
        assert last_pass is None
        assert since == contribution


def test_frontend_follow_up_reruns_only_its_dashboard_paths(
    member: tuple[Path, str],
) -> None:
    repository, base = member
    record_pass(repository, _FRONTEND, base)
    _commit(repository, {_BADGE_TEST: 'import { Badge } from "./Badge";\n// x\n'})

    _last_pass, since = paths_since_pass(
        repository, _FRONTEND, base, _contribution(repository, base)
    )
    selection = select_member_frontend(repository, since)

    assert selection.related == ("src/primitives/Badge.test.tsx",)
    assert not selection.fixture


def test_frontend_follow_up_without_dashboard_paths_skips(
    member: tuple[Path, str],
) -> None:
    repository, base = member
    record_pass(repository, _FRONTEND, base)
    _commit(repository, {_CORE: "VALUE = 3\n"})

    _last_pass, since = paths_since_pass(
        repository, _FRONTEND, base, _contribution(repository, base)
    )

    assert not select_member_frontend(repository, since).required
