"""Local reply file opening crosses the authenticated Host boundary without launching apps."""

from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from helpers.http_app import create_test_http_app
from perdura.infra.persistence.context.layout import (
    context_shared_root,
    context_workspace_root,
)
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.runtime.local_file_opener import SystemLocalFileOpener
from perdura.primitive.identities import ContextId


@dataclass(frozen=True)
class _RemoteState:
    remote_url: str = "https://files.example.ts.net:8443/dashboard/ui"


class _Authority:
    local_url = "http://127.0.0.1:8471"
    public_base_url = ""

    def state(self) -> _RemoteState:
        return _RemoteState()


@pytest.mark.anyio
async def test_local_file_opening_classifies_real_files_and_refuses_remote_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[tuple[Path, bool]] = []

    def record(self: SystemLocalFileOpener, path: Path, *, reveal: bool) -> None:
        opened.append((path, reveal))

    monkeypatch.setattr(SystemLocalFileOpener, "open", record)
    document = tmp_path / "report.md"
    document.write_text("# Report\n")
    script = tmp_path / "review.py"
    script.write_text("print('never run')\n")
    executable = tmp_path / "executable.md"
    executable.write_text("document with executable permission")
    executable.chmod(0o700)
    disguised = tmp_path / "disguised.txt"
    disguised.write_bytes(b"\x7fELFbinary")
    bundle = tmp_path / "Example.app"
    bundle.mkdir()
    alias = tmp_path / "alias.md"
    alias.symlink_to(script)
    instance = tmp_path / "instance"
    app = create_test_http_app(instance, authority_reader=_Authority())
    async with app.router.lifespan_context(app):
        headers = {
            "Authorization": f"Bearer {InstanceApiToken(instance).read()}",
            "Idempotency-Key": "open-local-file",
        }
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=_Authority.local_url
        ) as client:
            for target, reveal in (
                (document, False),
                (script, True),
                (executable, True),
                (disguised, True),
                (bundle, True),
                (alias, True),
            ):
                response = await client.post(
                    "/ui-api/v1/filesystem/open",
                    json={"path": str(target)},
                    headers=headers,
                )
                assert response.status_code == 204, response.text
                assert opened[-1] == (target.resolve(), reveal)
            personal = await client.get("/ui-api/v1/personal-context", headers=headers)
            assert personal.status_code == 200, personal.text
            context_id = personal.json()["context_id"]
            workspace = context_workspace_root(
                instance, ContextId(context_id)
            ).resolve()
            agent = context_shared_root(instance, ContextId(context_id)).resolve()
            destinations = [
                "report.md",
                str(workspace / "report.md"),
                str(agent / "notes.txt"),
                "../outside.txt",
                str(document),
            ]
            resolved = await client.post(
                f"/ui-api/v1/contexts/{context_id}/files/links",
                json={"destinations": destinations},
                headers=headers,
            )
            assert resolved.status_code == 200, resolved.text
            assert [(link["root"], link["path"]) for link in resolved.json()] == [
                ("workspace", "report.md"),
                ("workspace", "report.md"),
                ("agent", "notes.txt"),
                (None, str(document)),
            ]
            folder = tmp_path / "existing-project"
            folder.mkdir()
            (folder / "outside.md").symlink_to(document)
            created = await client.post(
                "/ui-api/v1/contexts",
                json={"name": "Files root links", "folder": str(folder)},
                headers={**headers, "Idempotency-Key": "existing-folder-links"},
            )
            assert created.status_code == 200, created.text
            owner = created.json()["context_id"]
            destinations = [
                str(folder / "report.md"),
                str(workspace / "notes.md"),
                str(context_shared_root(instance, ContextId(owner)) / "notes.txt"),
                "folder%20name/report.md",
                "docs/",
                "outside.md",
            ]
            resolved = await client.post(
                f"/ui-api/v1/contexts/{owner}/files/links",
                json={"destinations": destinations},
                headers=headers,
            )
            assert resolved.status_code == 200, resolved.text
            assert [(link["root"], link["path"]) for link in resolved.json()] == [
                ("workspace", "report.md"),
                ("user", "notes.md"),
                ("agent", "notes.txt"),
                ("workspace", "folder name/report.md"),
                ("workspace", "docs/index.md"),
                (None, str(document)),
            ]
            successful = list(opened)
            for target, status in (
                ("relative.md", 400),
                (str(tmp_path / "missing.txt"), 404),
            ):
                response = await client.post(
                    "/ui-api/v1/filesystem/open", json={"path": target}, headers=headers
                )
                assert response.status_code == status, response.text
            anonymous = await client.post(
                "/ui-api/v1/filesystem/open",
                json={"path": str(document)},
                headers={"Idempotency-Key": "anonymous"},
            )
            assert anonymous.status_code == 401
            remote = await client.post(
                "https://files.example.ts.net:8443/ui-api/v1/filesystem/open",
                json={"path": str(document)},
                headers=headers,
            )
            assert remote.status_code == 403
            assert opened == successful


pytestmark = pytest.mark.contract_family("public.api")
