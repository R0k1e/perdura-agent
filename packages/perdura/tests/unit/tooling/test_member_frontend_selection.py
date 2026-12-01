"""The member front-end shard runs the Dashboard tests related to its paths."""

import json
from pathlib import Path

import pytest
from git_command import git_output
from test_gate import app, select_member_frontend
from typer.testing import CliRunner

_WEB = "apps/dashboard-web"
_TREE = {
    f"{_WEB}/package.json": "{}\n",
    f"{_WEB}/src/primitives/Badge.tsx": "export const Badge = 1;\n",
    f"{_WEB}/src/primitives/Badge.test.tsx": 'import { Badge } from "./Badge";\n',
    f"{_WEB}/src/domains/chat/model.ts": "export const model = 1;\n",
    f"{_WEB}/src/styles/tokens.test.ts": 'import { readFileSync } from "node:fs";\n',
    f"{_WEB}/fixtures/catalog.tsx": "export {};\n",
    "schemas/openapi/ui-v1.json": "{}\n",
    "schemas/openapi/host-v1.json": "{}\n",
    "packages/perdura/src/perdura/api/app.py": "VALUE = 1\n",
}


@pytest.fixture
def dashboard_repository(tmp_path: Path) -> Path:
    for relative, text in _TREE.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git_output(tmp_path, "init", "--quiet")
    git_output(tmp_path, "add", "--all")
    return tmp_path


def test_component_change_starts_the_graph_from_the_component(
    dashboard_repository: Path,
) -> None:
    selection = select_member_frontend(
        dashboard_repository, (f"{_WEB}/src/primitives/Badge.tsx", "docs/notes.md")
    )

    assert selection.required
    assert selection.related == ("src/primitives/Badge.tsx",)
    assert selection.disk_readers == ("src/styles/tokens.test.ts",)
    assert selection.whole_suite == ()
    assert selection.fixture


def test_logic_change_runs_no_component_fixture(dashboard_repository: Path) -> None:
    selection = select_member_frontend(
        dashboard_repository, (f"{_WEB}/src/domains/chat/model.ts",)
    )

    assert selection.related == ("src/domains/chat/model.ts",)
    assert not selection.fixture


def test_fixture_change_runs_the_component_fixture(dashboard_repository: Path) -> None:
    selection = select_member_frontend(
        dashboard_repository, (f"{_WEB}/fixtures/catalog.tsx",)
    )

    assert selection.related == ("fixtures/catalog.tsx",)
    assert selection.fixture


def test_schema_change_starts_from_its_generated_client(
    dashboard_repository: Path,
) -> None:
    selection = select_member_frontend(
        dashboard_repository,
        ("schemas/openapi/ui-v1.json", "schemas/openapi/host-v1.json"),
    )

    assert selection.related == (
        "src/generated/ui/client.ts",
        "src/generated/ui/schemas/index.ts",
    )
    assert selection.fixture


@pytest.mark.parametrize(
    "path",
    (
        "packages/perdura/src/perdura/api/app.py",
        "schemas/openapi/host-v1.json",
        "apps/dashboard-desktop/src-tauri/src/main.rs",
        "docs/architecture/validation-and-receipts.md",
    ),
)
def test_backend_only_paths_skip_the_shard(
    dashboard_repository: Path, path: str
) -> None:
    selection = select_member_frontend(dashboard_repository, (path,))

    assert not selection.required
    assert selection.disk_readers == ()


@pytest.mark.parametrize(
    "path",
    ("package-lock.json", f"{_WEB}/package.json", f"{_WEB}/src/removed/Gone.tsx"),
    ids=("lockfile", "manifest", "deleted"),
)
def test_manifests_and_deletions_need_the_whole_suite(
    dashboard_repository: Path, path: str
) -> None:
    selection = select_member_frontend(
        dashboard_repository, (path, f"{_WEB}/src/primitives/Badge.tsx")
    )

    assert selection.whole_suite == (path,)
    assert selection.related == ()


def _replay(tmp_path: Path, paths: tuple[str, ...]) -> tuple[str, set[str]]:
    contribution = tmp_path / "contribution.json"
    contribution.write_text(
        json.dumps({"schema_version": 1, "paths": paths}), encoding="utf-8"
    )
    result = CliRunner().invoke(
        app,
        [
            "signetum-check",
            "member-frontend",
            "--validate-only",
            "--contribution-paths",
            str(contribution),
        ],
    )
    assert result.exit_code == 0, result.output
    related = {
        line.removeprefix("related_frontend=")
        for line in result.output.splitlines()
        if line.startswith("related_frontend=")
    }
    return result.output, related


def test_backend_member_skips_the_frontend_shard(tmp_path: Path) -> None:
    output, related = _replay(
        tmp_path, ("packages/perdura/src/perdura/api/__init__.py",)
    )

    assert "required=false" in output
    assert related == set()


def test_component_member_relates_only_its_component(tmp_path: Path) -> None:
    component = f"{_WEB}/src/domains/setup/SetupEntryBlock.tsx"
    output, related = _replay(tmp_path, (component,))

    assert "required=true" in output
    assert related == {component}
