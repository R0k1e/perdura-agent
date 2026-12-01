"""Startup reclamation never traverses a symlink into another owner's bytes."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from helpers.http_app import create_test_http_app, http_app_token
from perdura.abi.plugin.resource import ResourceDigest
from perdura.infra.persistence.instance.generation_gate import (
    InstanceStoreGenerationRejected,
)
from perdura.infra.persistence.instance.store_layout import (
    instance_message_log_path,
    instance_resources_root,
)
from perdura.kernel.resource.models import canonical_resource_locator

pytestmark = pytest.mark.contract_family("runtime.storage")

_PEER_BYTES = b"A committed immutable Resource belonging to the peer Instance."
_RESERVATION_BYTES = b"An interrupted publication belonging to the peer Instance."


@pytest.mark.anyio
@pytest.mark.parametrize(
    "symlink_at", ["instance-root", "instance-parent", "resource-root"]
)
async def test_startup_reclaims_only_its_own_bytes(
    tmp_path: Path, symlink_at: str
) -> None:
    peer = tmp_path / "peer"
    peer_app = create_test_http_app(peer)
    async with peer_app.router.lifespan_context(peer_app):
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {http_app_token(peer_app)}"},
            transport=httpx.ASGITransport(app=peer_app),
            base_url="http://perdura.test",
        ) as http:
            uploaded = await http.post(
                "/api/v1/files/upload",
                headers={"Idempotency-Key": "peer-committed-resource"},
                files={"file": ("peer.txt", _PEER_BYTES, "text/plain")},
            )
            assert uploaded.status_code == 200, uploaded.text
    peer_resource = instance_resources_root(peer) / str(
        canonical_resource_locator(ResourceDigest(sha256(_PEER_BYTES).hexdigest()))
    )
    assert peer_resource.read_bytes() == _PEER_BYTES
    reservation = instance_message_log_path(peer).with_name(
        ".domain.db.abcdefgh.provisioning"
    )
    reservation.write_bytes(_RESERVATION_BYTES)
    root = tmp_path / "instance"
    if symlink_at == "instance-root":
        root.symlink_to(peer, target_is_directory=True)
    elif symlink_at == "instance-parent":
        root.mkdir()
        (root / "_instance").symlink_to(peer / "_instance", target_is_directory=True)
    else:
        resource_root = instance_resources_root(root)
        resource_root.parent.mkdir(parents=True)
        resource_root.symlink_to(
            instance_resources_root(peer), target_is_directory=True
        )

    app = create_test_http_app(root)
    try:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                headers={"Authorization": f"Bearer {http_app_token(app)}"},
                transport=httpx.ASGITransport(app=app),
                base_url="http://perdura.test",
            ) as http:
                catalog = await http.get("/ui-api/v1/plugins/catalog")
                assert catalog.status_code == 200, catalog.text
    except (InstanceStoreGenerationRejected, PermissionError, NotADirectoryError):
        pass

    assert reservation.is_file(), "Startup deleted the peer's SQLite reservation"
    assert reservation.read_bytes() == _RESERVATION_BYTES
    assert peer_resource.is_file(), "Startup deleted the peer's committed Resource"
    assert peer_resource.read_bytes() == _PEER_BYTES
