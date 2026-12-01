"""The Dashboard's folder picker never offers a Perdura Instance folder."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.http_app import create_test_http_app, http_app_token
from helpers.served_http_app import serve_http_app, served_app_client

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]


async def test_the_picker_lists_home_without_any_instance_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    instance = home / ".perdura"
    # Another Instance, named like an ordinary folder: only what it wrote
    # when it opened says it is one.
    other_instance = home / "work"
    (home / "projects").mkdir(parents=True)
    (home / ".config").mkdir()
    (home / "notes.txt").write_text("not a folder", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))

    other = create_test_http_app(other_instance)
    async with other.router.lifespan_context(other):
        pass
    app = create_test_http_app(instance)
    async with app.router.lifespan_context(app):
        async with serve_http_app(app) as base_url:
            async with served_app_client(base_url, token=http_app_token(app)) as client:
                opened = await client.get("/ui-api/v1/filesystem/directories")
                inside = await client.get(
                    "/ui-api/v1/filesystem/directories",
                    params={"path": str(home / "projects")},
                )

    assert opened.status_code == 200, opened.text
    assert inside.status_code == 200, inside.text
    level = opened.json()
    assert Path(level["current"]) == home.resolve()
    assert instance.is_dir()
    assert other_instance.is_dir()
    folders = {path.name for path in home.iterdir() if path.is_dir()}
    listed = {entry["name"] for entry in level["directories"]}
    assert listed == folders - {instance.name, other_instance.name}
