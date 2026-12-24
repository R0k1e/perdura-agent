"""An Instance store the released v0.1.4 wrote opens with the settings it had.

A released Host activated a Plugin and recorded a webhook with its secret and
a delivery, a gateway profile and session, and an email connection and
binding. The current Host upgrades the store when it opens it: its one
partition per Instance object holds every setting, which reads the same
after a restart.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from helpers.http_sdk_lane_app import (
    LaneHost,
    application_services,
    headers,
    open_lane_host,
)
from perdura.infra.persistence.instance.damage_before_switch import (
    unreadable_before_switch,
)
from perdura.infra.persistence.instance.store_layout import (
    instance_message_log_path,
    instance_upgrade_snapshot_root,
    upgrade_snapshot_store,
)
from perdura.infra.persistence.instance.upgrade_snapshot import (
    UPGRADE_SNAPSHOT_FORMAT_REVISION,
    UpgradeSnapshotManifest,
)
from perdura.kernel.actor.state import InstanceState
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.storage")]

_RELEASED = (
    Path(__file__).parents[2]
    / "fixtures/persisted/released_step_work_1/instance_settings"
)
_SECRET_NAME = "MERGE_WEBHOOK_SECRET"  # pragma: allowlist secret
_OBJECT_PARTITIONS = (
    "instance.connection",
    "instance.directory",
    "instance.plugin",
    "instance.resource",
    "instance.settings",
)


def _partitions(root: Path) -> tuple[str, ...]:
    with closing(
        sqlite3.connect(f"{instance_message_log_path(root).as_uri()}?mode=ro", uri=True)
    ) as connection:
        return tuple(
            str(name)
            for (name,) in connection.execute(
                "SELECT partition FROM actor_state_partition ORDER BY partition"
            )
        )


async def _dashboard(host: LaneHost) -> dict[str, object]:
    views: dict[str, object] = {}
    for name, path in (
        ("catalog", "/ui-api/v1/plugins/catalog"),
        ("connections", "/ui-api/v1/plugins/im/connections"),
        ("settings", "/ui-api/v1/settings/instance"),
        ("plugin", "/ui-api/v1/plugins/tool-web/0.1.0/config"),
    ):
        response = await host.http.get(path, headers=headers(f"merge-{name}"))
        assert response.status_code == 200, response.text
        views[name] = response.json()
    return views


def _switch_from(root: Path, name: str, tmp_path: Path) -> Path:
    """An Instance whose version switch snapshot holds only this Instance store."""

    switched = tmp_path / name
    store = instance_message_log_path(root).relative_to(root)
    copy = upgrade_snapshot_store(switched, store)
    copy.parent.mkdir(parents=True)
    shutil.copyfile(instance_message_log_path(root), copy)
    (instance_upgrade_snapshot_root(switched) / "manifest.json").write_text(
        UpgradeSnapshotManifest(
            format_revision=UPGRADE_SNAPSHOT_FORMAT_REVISION,
            return_revision="earlier",
            taken_at=0.0,
            stores=(store,),
        ).model_dump_json()
    )
    return switched


def _durable(state: InstanceState) -> dict[str, object]:
    """What the operator configured; connection runtime facts are re-derived."""

    return state.model_dump(
        mode="json",
        exclude={
            "log_position": True,
            "gateways": {"runtime_failures", "runtime_ready"},
        },
    )


async def test_a_released_instance_store_keeps_its_settings(tmp_path: Path) -> None:
    root = tmp_path / "instance"
    shutil.copytree(_RELEASED / "instance", root)
    personal = ContextId(
        json.loads((_RELEASED / "identities.json").read_text())["personal_id"]
    )
    switched = _switch_from(root, "switch-released", tmp_path)

    async with open_lane_host(root) as host:
        views = await _dashboard(host)
        opened = application_services(host).runtime.state

    assert _partitions(root) == _OBJECT_PARTITIONS
    assert [str(item.config.endpoint_id) for item in opened.webhooks.endpoints] == [
        "merge-endpoint"
    ]
    assert opened.webhooks.deliveries
    assert [item.name for item in opened.settings.secret_bindings] == [_SECRET_NAME]
    assert "tool-web" in {
        str(activation.name) for activation in opened.plugins.activations
    }
    assert opened.gateways.profiles and opened.gateways.sessions
    assert [str(item.binding_id) for item in opened.gateways.email_bindings] == [
        "merge-binding"
    ]
    assert opened.gateways.email_connections
    assert opened.contexts.personal_context_id == personal
    async with open_lane_host(root) as host:
        assert await _dashboard(host) == views
        assert _durable(application_services(host).runtime.state) == _durable(opened)
    # A Context ready before the switch is found in the released store.
    refusal = ValueError("refused after the switch")
    assert unreadable_before_switch(switched, personal, refusal)
    assert not unreadable_before_switch(switched, ContextId("absent"), refusal)
