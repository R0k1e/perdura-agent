"""Killed package admission retains committed bytes and reclaims owned residue."""

from __future__ import annotations

import asyncio
import json
from hashlib import sha256
from multiprocessing.connection import Connection
from pathlib import Path

import httpx
import perdura.primitive.durable_io as durable_io
import pytest
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.http_app import create_test_http_app, http_app_token
from perdura.abi.notice.message import Message
from perdura.abi.plugin.resource import ResourceDigest
from perdura.contracts.dashboard.plugins import DashboardPluginCatalogView
from perdura.infra.persistence.instance.store_layout import instance_resources_root
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.infra.plugin.package_archive import build_canonical_plugin_package
from perdura.kernel.instance.plugin_commands import ADMIT_INSTANCE_PLUGIN
from perdura.kernel.messaging.actor_current_state import ActorStateCommitPlan
from perdura.kernel.messaging.command import CommandFingerprint
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.messaging.message_tombstone import MessageTombstone
from perdura.kernel.resource.models import canonical_resource_locator
from perdura.primitive.identities import CommandId, CommandName
from pydantic import BaseModel, ConfigDict

pytestmark = pytest.mark.contract_family("runtime.plugins")

_NAME = "crash-admission"
_RETAINED_NAME = "retained-admission"
_UPLOAD = "/ui-api/v1/plugins/package"
_HEADERS = {"Idempotency-Key": "crash-package-admission"}


class _ResourceCut(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    temporary: str
    published: str


def _package(source: Path, name: str) -> bytes:
    source.mkdir(parents=True)
    (source / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": name,
                "version": "1.0.0",
                "description": "A package whose admission survives Host death",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (source / "dev.perdura").mkdir()
    (source / "dev.perdura" / "plugin.py").write_text(
        "def register(ctx):\n    return None\n", encoding="utf-8"
    )
    return build_canonical_plugin_package(source).content


def _admission_host(root: Path, connection: Connection, cut: str) -> None:
    content = (root.parent / "crash-package.zip").read_bytes()
    target = instance_resources_root(root) / str(
        canonical_resource_locator(ResourceDigest(sha256(content).hexdigest()))
    )
    active: _ResourceCut | None = None
    original_link = durable_io.os.link
    original_commit = SQLiteMessageLog.commit_batch

    def link(temporary: Path, published: Path) -> None:
        nonlocal active
        if published != target:
            original_link(temporary, published)
            return
        assert temporary.read_bytes() == content
        active = _ResourceCut(
            temporary=str(temporary.relative_to(root)),
            published=str(published.relative_to(root)),
        )
        if cut == "temporary-before-link":
            hold_host_at_cut(connection, active.model_dump_json().encode())
        original_link(temporary, published)
        if cut == "linked-before-catalog":
            hold_host_at_cut(connection, active.model_dump_json().encode())

    async def commit(
        self: SQLiteMessageLog,
        *,
        command_id: CommandId,
        command_name: CommandName,
        command_fingerprint: CommandFingerprint,
        messages: tuple[Message, ...],
        state_plan: ActorStateCommitPlan,
        tombstones: tuple[MessageTombstone, ...] = (),
    ) -> AppendReceipt:
        receipt = await original_commit(
            self,
            command_id=command_id,
            command_name=command_name,
            command_fingerprint=command_fingerprint,
            messages=messages,
            state_plan=state_plan,
            tombstones=tombstones,
        )
        if command_name == ADMIT_INSTANCE_PLUGIN and cut == "catalog-committed":
            assert active is not None
            hold_host_at_cut(connection, active.model_dump_json().encode())
        return receipt

    async def run() -> None:
        app = create_test_http_app(root)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                headers={"Authorization": f"Bearer {http_app_token(app)}"},
                transport=httpx.ASGITransport(app=app),
                base_url="http://perdura.test",
            ) as http:
                retained = await http.post(
                    _UPLOAD,
                    files={
                        "file": (
                            "retained.zip",
                            (root.parent / "retained-package.zip").read_bytes(),
                            "application/zip",
                        )
                    },
                    headers={"Idempotency-Key": "retained-package-admission"},
                )
                assert retained.status_code == 200, retained.text
                with pytest.MonkeyPatch.context() as patch:
                    patch.setattr(durable_io.os, "link", link)
                    patch.setattr(SQLiteMessageLog, "commit_batch", commit)
                    response = await http.post(
                        _UPLOAD,
                        files={"file": ("package.zip", content, "application/zip")},
                        headers=_HEADERS,
                    )
                    raise AssertionError(
                        f"Admission never reached cut: {response.text}"
                    )

    asyncio.run(run())


@pytest.mark.anyio
@pytest.mark.parametrize(
    "cut", ["temporary-before-link", "linked-before-catalog", "catalog-committed"]
)
async def test_a_killed_plugin_admission_reopens_and_retries_exact_package(
    tmp_path: Path, cut: str
) -> None:
    root = tmp_path / "instance"
    content = _package(tmp_path / "source", _NAME)
    retained = _package(tmp_path / "retained-source", _RETAINED_NAME)
    (tmp_path / "crash-package.zip").write_bytes(content)
    (tmp_path / "retained-package.zip").write_bytes(retained)
    evidence = _ResourceCut.model_validate_json(
        await kill_host_at_cut(_admission_host, root, cut)
    )
    temporary = root / evidence.temporary
    published = root / evidence.published
    committed = cut == "catalog-committed"
    assert temporary.exists() == (not committed)
    assert published.exists() == (cut != "temporary-before-link")
    if published.exists():
        assert published.read_bytes() == content

    app = create_test_http_app(root)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {http_app_token(app)}"},
            transport=httpx.ASGITransport(app=app),
            base_url="http://perdura.test",
        ) as http:
            catalog_response = await http.get("/ui-api/v1/plugins/catalog")
            assert catalog_response.status_code == 200, catalog_response.text
            before = DashboardPluginCatalogView.model_validate_json(
                catalog_response.content
            )
            matching_before = tuple(
                item for item in before.packages if item.name == _NAME
            )
            assert len(matching_before) == int(committed)
            unbound_packages = {_NAME, _RETAINED_NAME}
            assert {binding.name for binding in before.bindings.instance}.isdisjoint(
                unbound_packages
            )
            assert (temporary.exists(), published.exists()) == (False, committed), (
                "Owned Resource publication residue survived restart",
                temporary,
                published,
            )
            directory_before = await http.get("/ui-api/v1/workspaces")
            assert directory_before.status_code == 200, directory_before.text
            context_ids = tuple(
                item["context_id"] for item in directory_before.json()["items"]
            )
            bindings_before: dict[str, object] = {}
            for context_id in context_ids:
                bindings = await http.get(f"/ui-api/v1/contexts/{context_id}/plugins")
                assert bindings.status_code == 200, bindings.text
                bindings_before[context_id] = bindings.json()
                locally_bound = {
                    binding["name"]
                    for binding in bindings.json()["bindings"]
                    if binding["binding"] is not None
                }
                assert locally_bound.isdisjoint(unbound_packages)
            exported_retained = await http.get(
                f"/ui-api/v1/plugins/{_RETAINED_NAME}/1.0.0/package"
            )
            assert exported_retained.status_code == 200, exported_retained.text
            assert exported_retained.content == retained
            for _ in range(2):
                response = await http.post(
                    _UPLOAD,
                    files={"file": ("package.zip", content, "application/zip")},
                    headers=_HEADERS,
                )
                assert response.status_code == 200, response.text
                assert response.json()["content_digest"] == sha256(content).hexdigest()
            after_response = await http.get("/ui-api/v1/plugins/catalog")
            assert after_response.status_code == 200, after_response.text
            after = DashboardPluginCatalogView.model_validate_json(
                after_response.content
            )
            matching_after = tuple(
                item for item in after.packages if item.name == _NAME
            )
            assert len(matching_after) == 1
            assert tuple(
                (version.version, version.content_digest)
                for version in matching_after[0].versions
            ) == (("1.0.0", sha256(content).hexdigest()),)
            assert after.bindings == before.bindings
            contexts = await http.get("/ui-api/v1/workspaces")
            assert contexts.status_code == 200, contexts.text
            assert (
                tuple(item["context_id"] for item in contexts.json()["items"])
                == context_ids
            )
            for context_id in context_ids:
                bindings = await http.get(f"/ui-api/v1/contexts/{context_id}/plugins")
                assert bindings.status_code == 200, bindings.text
                assert bindings.json() == bindings_before[context_id]
            exported = await http.get(f"/ui-api/v1/plugins/{_NAME}/1.0.0/package")
            assert exported.status_code == 200, exported.text
            assert exported.content == content
            assert published.read_bytes() == content
            assert tuple(published.parent.glob(f".{published.name}.*.tmp")) == ()
