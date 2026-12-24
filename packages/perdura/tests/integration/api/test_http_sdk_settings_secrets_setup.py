"""Recovered scoped settings, secret redaction, and setup lifecycle behavior.

All observations go through the real Dashboard HTTP plane of the production
composition root, so inheritance, redaction, and setup phases are read exactly
as a user-visible client reads them.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from helpers.http_sdk_lane_app import (
    LaneHost,
    headers,
    open_shared_lane_host,
)
from helpers.json_narrowing import as_dict, as_list
from helpers.tool_sandbox_lane_support import observed_once
from perdura.abi.context import ContextRevision
from perdura.abi.json import JsonObject
from perdura.abi.notice.message_history import MessageHistoryPage
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.security import SecretLocalDecision
from perdura.contracts.config.sections.secrets import SecretLocatorView
from perdura.contracts.dashboard.contexts import DashboardPersonalContextView
from perdura.contracts.dashboard.scopes import (
    ConfigValueSource,
    DashboardScopedSettingsDocumentView,
)
from perdura.sdk import RemoteProblemEnvelope

_RUNTIME_MODE = {"surface_kind": "web-browser"}
_EXECUTION_PREFIX = "execution."
_SECRET_PLAINTEXT = "sk-recovered-plaintext-value"  # pragma: allowlist secret


# Host-backed tests in this file use the xdist-worker lane from the session loop.
def _field(document: dict[str, object], key: str) -> dict[str, object]:
    fields = as_list(document["fields"], description="fields")
    available: list[object] = []
    for raw_field in fields:
        field = as_dict(raw_field, description="fields entry")
        available.append(field.get("key"))
        if field["key"] == key:
            return field
    raise KeyError(
        "test_http_sdk_settings_secrets_setup._field: settings field is absent; "
        f"key={key!r} available={available!r}"
    )


async def _document(host: LaneHost, path: str, *, request_id: str) -> dict[str, object]:
    response = await host.http.get(
        path, params=_RUNTIME_MODE, headers=headers(request_id)
    )
    if response.status_code != 200:
        raise RuntimeError(
            "test_http_sdk_settings_secrets_setup._document: settings read failed; "
            f"path={path!r} status={response.status_code} body={response.text!r}"
        )
    return response.json()


@pytest.mark.asyncio(loop_scope="session")
async def test_scoped_settings_document_exposes_field_state_and_provider_metadata(
    host: LaneHost,
) -> None:
    document = await _document(
        host, "/ui-api/v1/settings/instance", request_id="settings-global-read"
    )

    timezone = _field(document, "profile.user_timezone")
    registry = _field(document, "models.models")

    assert document["scope"] == "instance"
    assert set(timezone) >= {
        "key",
        "local_value",
        "effective_value",
        "inherited_from",
        "editable",
        "secret",
        "supported_scopes",
    }
    assert timezone["inherited_from"] in {"builtin", "instance"}
    assert registry["supported_scopes"] == ["instance"]
    protocol_details = registry["metadata"]["protocol_details"]
    assert protocol_details
    subscription_names = {
        item["name"]
        for item in protocol_details
        if item["auth_mode"] == "local_subscription"
    }
    assert subscription_names == {"claude-code", "openai-codex"}
    for provider in protocol_details:
        assert set(provider) == {
            "name",
            "auth_mode",
            "default_api_base_url",
            "supports_custom_base_url",
            "auth_label",
            "auth_copy",
            "requires_api_key",
            "accepts_auth_file",
            "account_usage_access_mode",
            "auth_file_path",
            "login_status",
        }


@pytest.mark.asyncio(loop_scope="session")
async def test_builtin_source_reports_the_value_the_runtime_executes_with(
    host: LaneHost,
) -> None:
    """A field nobody set still has a value, and the document states that value.

    The document used to build its built-in layer from an empty view model whose
    fields were all None, so an execution field nobody had touched reported no
    value while the runtime was executing with a concrete one. There is one
    authority for a built-in default now, and it is the same state the runtime
    reads.
    """
    document = await _document(
        host, "/ui-api/v1/settings/instance", request_id="settings-builtin-read"
    )

    builtin_fields = [
        field
        for field in as_list(document["fields"], description="fields")
        if field["key"].startswith(_EXECUTION_PREFIX)
        and field["inherited_from"] == "builtin"
    ]
    assert builtin_fields, "expected at least one execution field on the builtin layer"

    valueless = [
        field["key"] for field in builtin_fields if field["effective_value"] is None
    ]
    assert valueless == []

    # The host contributes the default it is the authority for, its zone.
    timezone = _field(document, "profile.user_timezone")
    assert isinstance(timezone["effective_value"], str)
    assert timezone["effective_value"] != ""


@pytest.mark.asyncio(loop_scope="session")
async def test_instance_scope_is_served_and_named_instance(host: LaneHost) -> None:
    """The Instance settings plane says ``instance`` in its route and values."""

    written = await host.http.patch(
        "/ui-api/v1/settings/instance",
        params=_RUNTIME_MODE,
        json={"profile": {"user_timezone": "UTC"}},
        headers=headers("settings-instance-timezone", "settings-instance-timezone-key"),
    )
    assert written.status_code == 200, written.text
    document = await _document(
        host, "/ui-api/v1/settings/instance", request_id="settings-instance-reload"
    )
    timezone = _field(document, "profile.user_timezone")
    retired_route = await host.http.get(
        "/ui-api/v1/settings/global",
        params=_RUNTIME_MODE,
        headers=headers("settings-retired-route"),
    )
    released = await host.http.patch(
        "/ui-api/v1/settings/instance",
        params=_RUNTIME_MODE,
        json={"profile": {"user_timezone": None}},
        headers=headers("settings-instance-release", "settings-instance-release-key"),
    )

    assert document["scope"] == "instance"
    assert timezone["local_value"] == "UTC"
    assert timezone["inherited_from"] == "instance"
    assert retired_route.status_code == 404
    assert released.status_code == 200, released.text


@pytest.mark.asyncio(loop_scope="session")
async def test_interaction_notification_preferences_are_instance_state(
    host: LaneHost,
) -> None:
    response = await host.http.patch(
        "/ui-api/v1/settings/instance",
        params=_RUNTIME_MODE,
        json={
            "notifications": {
                "interaction_popup_enabled": True,
                "interaction_sound_enabled": True,
            }
        },
        headers=headers(
            "settings-notification-enable", "settings-notification-enable-key"
        ),
    )
    assert response.status_code == 200, response.text

    document = response.json()
    assert (
        _field(document, "notifications.interaction_popup_enabled")["effective_value"]
        is True
    )
    assert (
        _field(document, "notifications.interaction_sound_enabled")["effective_value"]
        is True
    )

    reset = await host.http.patch(
        "/ui-api/v1/settings/instance",
        params=_RUNTIME_MODE,
        json={
            "notifications": {
                "interaction_popup_enabled": False,
                "interaction_sound_enabled": False,
            }
        },
        headers=headers(
            "settings-notification-disable", "settings-notification-disable-key"
        ),
    )
    assert reset.status_code == 200, reset.text


@pytest.mark.asyncio(loop_scope="session")
async def test_a_whole_always_allow_list_keeps_each_command_and_extent(
    host: LaneHost,
) -> None:
    """A caller may send back what it read, whole or by kind and target alone."""

    command: dict[str, object] = {
        "kind": "shell-external",
        "target": "make build",
        "extent": "containing",
        "command": {
            "argv": ["make", "build"],
            "cwd": "/srv/project",
            "elevated": False,
            "input_digest": None,
        },
    }
    host_name: dict[str, object] = {
        "kind": "network",
        "target": "example.test:443",
        "extent": "exact",
        "command": None,
    }

    async def write(step: str, entries: list[dict[str, object]]) -> object:
        response = await host.http.patch(
            "/ui-api/v1/settings/instance",
            params=_RUNTIME_MODE,
            json={"execution": {"always_allow": entries}},
            headers=headers(f"always-allow-{step}", f"always-allow-{step}-key"),
        )
        assert response.status_code == 200, response.text
        document = await _document(
            host, "/ui-api/v1/settings/instance", request_id=f"always-allow-{step}-read"
        )
        return _field(document, "execution.always_allow")["effective_value"]

    assert await write("first", [command, host_name]) == [command, host_name]
    assert await write("whole", [command]) == [command]
    named = {"kind": command["kind"], "target": command["target"]}
    assert await write("named", [host_name, named]) == [host_name, command]
    assert await write("none", []) == []


@pytest.mark.asyncio(loop_scope="session")
async def test_sandbox_and_approval_are_instance_settings(
    host: LaneHost,
) -> None:
    instance_document = await _document(
        host, "/ui-api/v1/settings/instance", request_id="settings-scope-instance"
    )
    personal = await host.http.get(
        "/ui-api/v1/personal-context", headers=headers("settings-scope-personal")
    )
    assert personal.status_code == 200, personal.text
    context_id = personal.json()["context_id"]
    context_document = await _document(
        host,
        f"/ui-api/v1/contexts/{context_id}/settings",
        request_id="settings-scope-context",
    )

    def keys(document: dict[str, object]) -> set[str]:
        return {
            str(field["key"])
            for field in as_list(document["fields"], description="fields")
        }

    instance_execution_keys = {
        key for key in keys(instance_document) if key.startswith(_EXECUTION_PREFIX)
    }
    context_execution_keys = {
        key for key in keys(context_document) if key.startswith(_EXECUTION_PREFIX)
    }

    assert {
        "execution.sandbox",
        "execution.approval",
        "execution.network",
    } <= instance_execution_keys
    # Sandbox, approval, and network are instance settings. A context document
    # does not carry them.
    assert context_execution_keys.isdisjoint(
        {"execution.sandbox", "execution.approval", "execution.network"}
    )
    assert context_document["scope"] == "context"
    assert context_document["context_id"] == context_id


@pytest.mark.asyncio(loop_scope="session")
async def test_dashboard_sandbox_policy_precedence_clear_and_confirmation(
    tmp_path: Path,
) -> None:
    async with open_shared_lane_host(tmp_path / "settings-instance") as host:
        personal = await host.http.get(
            "/ui-api/v1/personal-context", headers=headers("sandbox-policy-personal")
        )
        assert personal.status_code == 200, personal.text
        context_id = personal.json()["context_id"]
        context_path = f"/ui-api/v1/contexts/{context_id}/settings"

        instance_base = await host.http.patch(
            "/ui-api/v1/settings/instance",
            params=_RUNTIME_MODE,
            json={"execution": {"sandbox": "workspace-write"}},
            headers=headers("sandbox-policy-instance-base", "sandbox-policy-key-0"),
        )
        assert instance_base.status_code == 200, instance_base.text
        assert (
            _field(instance_base.json(), "execution.sandbox")["effective_value"]
            == "workspace-write"
        )
        current = await _document(
            host, context_path, request_id="sandbox-policy-context-current"
        )

        # confirm_dangerous_skip is not a context settings field.
        rejected = await host.http.patch(
            context_path,
            params=_RUNTIME_MODE,
            json={
                "expected_revision": current["revision"],
                "patch": {"execution": {"sandbox": "full-access"}},
                "confirm_dangerous_skip": True,
            },
            headers=headers(
                "sandbox-policy-dangerous-rejected", "sandbox-policy-key-1"
            ),
        )
        assert rejected.status_code == 400

        # A context statement of sandbox is not a control.
        context_response = await host.http.patch(
            context_path,
            params=_RUNTIME_MODE,
            json={
                "expected_revision": current["revision"],
                "patch": {"execution": {"sandbox": "full-access"}},
            },
            headers=headers("sandbox-policy-context-sandbox", "sandbox-policy-key-2"),
        )
        assert context_response.status_code == 400, context_response.text
        after_refusal = await _document(
            host, context_path, request_id="sandbox-policy-after-refusal"
        )
        assert after_refusal["revision"] == current["revision"]
        # Clearing a context sandbox override is obsolete: context cannot state it.

        # full-access does not select approval never and does not install a grant.
        instance_full = await host.http.patch(
            "/ui-api/v1/settings/instance",
            params=_RUNTIME_MODE,
            json={"execution": {"sandbox": "full-access"}},
            headers=headers("sandbox-policy-instance-full", "sandbox-policy-key-6"),
        )
        assert instance_full.status_code == 200, instance_full.text
        assert (
            _field(instance_full.json(), "execution.sandbox")["effective_value"]
            == "full-access"
        )
        assert (
            _field(instance_full.json(), "execution.approval")["effective_value"]
            == "on-request"
        )


@pytest.mark.asyncio(loop_scope="session")
async def test_context_settings_override_instance_default_and_clear_back_to_it(
    host: LaneHost,
) -> None:
    personal = await host.http.get(
        "/ui-api/v1/personal-context", headers=headers("settings-inherit-personal")
    )
    assert personal.status_code == 200, personal.text
    context_id = personal.json()["context_id"]
    context_path = f"/ui-api/v1/contexts/{context_id}/settings"

    instance_default = await host.http.patch(
        "/ui-api/v1/settings/instance",
        params=_RUNTIME_MODE,
        json={"profile": {"user_timezone": "UTC"}},
        headers=headers("settings-inherit-global", "settings-inherit-global-key"),
    )
    assert instance_default.status_code == 200, instance_default.text
    inherited_instance = await _document(
        host, context_path, request_id="settings-inherit-from-instance"
    )

    context_override = await host.http.patch(
        context_path,
        params=_RUNTIME_MODE,
        json={
            "expected_revision": inherited_instance["revision"],
            "patch": {"profile": {"user_timezone": "Europe/Paris"}},
        },
        headers=headers("settings-inherit-context", "settings-inherit-context-key"),
    )
    assert context_override.status_code == 200, context_override.text
    override = _field(context_override.json(), "profile.user_timezone")
    assert override["local_value"] == "Europe/Paris"
    assert override["effective_value"] == "Europe/Paris"
    assert override["inherited_from"] == "context"

    cleared = await host.http.patch(
        context_path,
        params=_RUNTIME_MODE,
        json={
            "expected_revision": context_override.json()["revision"],
            "patch": {"profile": {"user_timezone": None}},
        },
        headers=headers("settings-inherit-clear", "settings-inherit-clear-key"),
    )
    assert cleared.status_code == 200, cleared.text
    from_instance = _field(inherited_instance, "profile.user_timezone")
    after_clear = _field(cleared.json(), "profile.user_timezone")

    assert from_instance["local_value"] is None
    assert from_instance["effective_value"] == "UTC"
    assert from_instance["inherited_from"] == "instance"
    assert after_clear["local_value"] is None
    assert after_clear["effective_value"] == "UTC"
    assert after_clear["inherited_from"] == "instance"


@pytest.mark.asyncio(loop_scope="session")
async def test_plugin_payload_configuration_stays_owned_by_the_plugin_surface(
    host: LaneHost,
) -> None:
    plugin_version = "0.1.0"
    activated = await host.http.post(
        f"/ui-api/v1/plugins/email/{plugin_version}/activate",
        params={"scope": "instance"},
        headers=headers("settings-plugin-activate", "settings-plugin-activate-key"),
    )
    written = await host.http.post(
        f"/ui-api/v1/plugins/email/{plugin_version}/config",
        json={"values": {}},
        headers=headers("settings-plugin-write", "settings-plugin-write-key"),
    )
    document = await _document(
        host, "/ui-api/v1/settings/instance", request_id="settings-plugin-read"
    )
    options = await host.http.get(
        "/ui-api/v1/plugins/options", headers=headers("settings-plugin-options")
    )

    field_keys = {
        field["key"] for field in as_list(document["fields"], description="fields")
    }

    assert activated.status_code == 200, activated.text
    assert written.status_code == 200
    assert written.json()["name"] == "email"
    assert written.json()["version"] == plugin_version
    assert not any(key.startswith("plugins.") for key in field_keys)
    assert options.status_code == 200
    assert set(options.json()) == {"web_search_providers", "browser_backends"}


@pytest.mark.asyncio(loop_scope="session")
async def test_invalid_provider_model_and_disallowed_scope_fields_are_validation_errors(
    host: LaneHost,
) -> None:
    personal_response = await host.http.get(
        "/ui-api/v1/personal-context", headers=headers("settings-reject-personal")
    )
    assert personal_response.status_code == 200, personal_response.text
    personal = DashboardPersonalContextView.model_validate(personal_response.json())
    context_path = f"/ui-api/v1/contexts/{personal.context_id}/settings"
    before_context = await _document(
        host, context_path, request_id="settings-reject-context-before"
    )
    before_instance = await _document(
        host,
        "/ui-api/v1/settings/instance",
        request_id="settings-reject-instance-before",
    )
    after_position = 0
    while True:
        history = await host.http.get(
            "/ui-api/v1/instance/history/messages",
            params={"after_position": after_position},
            headers=headers("settings-reject-history-before"),
        )
        assert history.status_code == 200, history.text
        page = MessageHistoryPage.model_validate(history.json())
        if page.records:
            after_position = page.records[-1].position
        if page.next_after_position is None:
            break

    invalid_model = await host.http.patch(
        "/ui-api/v1/settings/instance",
        params=_RUNTIME_MODE,
        json={"models": {"models": [{"model_id": "orphan", "model_name": "orphan"}]}},
        headers=headers("settings-reject-model", "settings-reject-model-key"),
    )
    disallowed_scope = await host.http.patch(
        context_path,
        params=_RUNTIME_MODE,
        json={
            "expected_revision": before_context["revision"],
            "patch": {"execution": {"temperature": 0.7}},
        },
        headers=headers("settings-reject-scope", "settings-reject-scope-key"),
    )
    instance_only = await host.http.patch(
        context_path,
        params=_RUNTIME_MODE,
        json={
            "expected_revision": before_context["revision"],
            "patch": {"notifications": {"interaction_sound_enabled": True}},
        },
        headers=headers(
            "settings-reject-instance-only", "settings-reject-instance-only-key"
        ),
    )
    document = await _document(
        host, "/ui-api/v1/settings/instance", request_id="settings-reject-read"
    )

    assert invalid_model.status_code == 400
    assert invalid_model.json()["detail"]["code"] == "validation"
    assert disallowed_scope.status_code == 400
    assert disallowed_scope.json()["detail"]["code"] == "validation"
    assert instance_only.status_code == 400
    assert instance_only.json()["detail"]["code"] == "validation"
    assert document == before_instance
    after_history = await host.http.get(
        "/ui-api/v1/instance/history/messages",
        params={"after_position": after_position},
        headers=headers("settings-reject-history-after"),
    )
    assert after_history.status_code == 200, after_history.text
    assert MessageHistoryPage.model_validate(after_history.json()).records == ()
    assert (
        await _document(host, context_path, request_id="settings-reject-context-after")
        == before_context
    )
    assert all(
        entry["model_id"] != "orphan"
        for entry in as_list(
            _field(document, "models.models")["effective_value"],
            description="models.models effective_value",
        )
    )


@pytest.mark.asyncio(loop_scope="session")
async def test_secret_writes_and_deletes_affect_only_the_requested_owner(
    host: LaneHost,
) -> None:
    personal = await host.http.get(
        "/ui-api/v1/personal-context", headers=headers("secrets-owner-personal")
    )
    assert personal.status_code == 200, personal.text
    context_id = personal.json()["context_id"]
    context_path = f"/ui-api/v1/contexts/{context_id}"
    context_before = await _document(
        host, f"{context_path}/settings", request_id="secrets-owner-context-before"
    )
    context_revision = context_before["revision"]
    assert isinstance(context_revision, int)

    instance_before = await _document(
        host, "/ui-api/v1/settings/instance", request_id="secrets-owner-global-before"
    )
    prior_instance_entries = as_list(
        _field(instance_before, "secrets.locators")["local_value"],
        description="Instance secrets before this write",
    )
    instance_write = await host.http.patch(
        "/ui-api/v1/settings/instance/secrets/GLOBAL_TOKEN",
        json={"decision": "bind", "value": _SECRET_PLAINTEXT},
        headers=headers("secrets-owner-global", "secrets-owner-global-key"),
    )
    context_write = await host.http.patch(
        f"{context_path}/secrets/CONTEXT_TOKEN",
        json={
            "expected_revision": context_revision,
            "decision": "bind",
            "value": _SECRET_PLAINTEXT,
        },
        headers=headers("secrets-owner-context", "secrets-owner-context-key"),
    )
    context_document = await _document(
        host,
        f"{context_path}/settings",
        request_id="secrets-owner-context-read",
    )
    deleted = await host.http.patch(
        f"{context_path}/secrets/CONTEXT_TOKEN",
        json={
            "expected_revision": context_document["revision"],
            "decision": "disable",
        },
        headers=headers("secrets-owner-delete", "secrets-owner-delete-key"),
    )
    after_delete = await _document(
        host,
        f"{context_path}/settings",
        request_id="secrets-owner-context-after",
    )
    instance_document = await _document(
        host, "/ui-api/v1/settings/instance", request_id="secrets-owner-global-read"
    )

    locators = _field(context_document, "secrets.locators")
    remaining = _field(after_delete, "secrets.locators")
    instance_locators = _field(instance_document, "secrets.locators")
    instance_local_entries = as_list(
        instance_locators["local_value"], description="local_value"
    )
    assert {entry["key"] for entry in instance_local_entries} == {
        *(entry["key"] for entry in prior_instance_entries),
        "GLOBAL_TOKEN",
    }
    assert [
        entry for entry in instance_local_entries if entry["key"] != "GLOBAL_TOKEN"
    ] == [entry for entry in prior_instance_entries if entry["key"] != "GLOBAL_TOKEN"]

    assert instance_write.json() == {
        "key": "GLOBAL_TOKEN",
        "origin": None,
        "configured": True,
        "source": "instance",
        "local_decision": "bind",
        "effective_source": "instance",
    }
    assert context_write.status_code == 200, context_write.text
    assert context_write.json()["context_id"] == context_id
    assert context_write.json()["scope"] == "context"
    assert context_write.json()["revision"] == context_revision + 1
    assert _SECRET_PLAINTEXT not in context_write.text
    local_entries = as_list(locators["local_value"], description="local_value")
    assert [entry["key"] for entry in local_entries] == ["CONTEXT_TOKEN"]
    effective_keys = {
        entry["key"]
        for entry in as_list(locators["effective_value"], description="effective_value")
    }
    assert effective_keys == {"CONTEXT_TOKEN"}
    assert deleted.status_code == 200, deleted.text
    disabled = next(
        entry
        for entry in as_list(remaining["local_value"], description="local_value")
        if entry["key"] == "CONTEXT_TOKEN"
    )
    assert disabled["local_decision"] == "disable"
    assert disabled["configured"] is False
    instance_local_keys = {
        entry["key"]
        for entry in as_list(
            instance_locators["local_value"], description="local_value"
        )
    }
    assert "GLOBAL_TOKEN" in instance_local_keys


@pytest.mark.asyncio(loop_scope="session")
async def test_missing_context_secret_owner_is_not_found_and_absent_key_can_be_disabled(
    host: LaneHost,
) -> None:
    absent_owner = await host.http.patch(
        f"/ui-api/v1/contexts/{'f' * 64}/secrets/ANY",
        json={
            "expected_revision": 0,
            "decision": "bind",
            "value": _SECRET_PLAINTEXT,
        },
        headers=headers("secrets-missing-owner", "secrets-missing-owner-key"),
    )
    personal = await host.http.get(
        "/ui-api/v1/personal-context", headers=headers("secrets-missing-personal")
    )
    assert personal.status_code == 200, personal.text
    context_id = personal.json()["context_id"]
    current = await _document(
        host,
        f"/ui-api/v1/contexts/{context_id}/settings",
        request_id="secrets-missing-context-current",
    )
    current_revision = current["revision"]
    assert isinstance(current_revision, int)
    absent_key = await host.http.patch(
        f"/ui-api/v1/contexts/{context_id}/secrets/ABSENT_KEY",
        json={"expected_revision": current_revision, "decision": "disable"},
        headers=headers("secrets-missing-key", "secrets-missing-key-key"),
    )

    assert absent_owner.status_code == 404
    assert absent_owner.json()["detail"]["code"] == "not_found"
    assert absent_key.status_code == 200, absent_key.text
    disabled_document = absent_key.json()
    assert disabled_document["context_id"] == context_id
    assert disabled_document["revision"] == current_revision + 1
    disabled_locators = _field(disabled_document, "secrets.locators")
    disabled_entries = as_list(
        disabled_locators["local_value"], description="local_value"
    )
    disabled_entry = next(
        entry for entry in disabled_entries if entry["key"] == "ABSENT_KEY"
    )
    assert disabled_entry["key"] == "ABSENT_KEY"
    assert disabled_entry["configured"] is False
    assert disabled_entry["source"] == "context"
    assert disabled_entry["local_decision"] == "disable"
    assert disabled_entry["effective_source"] is None


@pytest.mark.asyncio(loop_scope="session")
async def test_public_settings_documents_expose_only_secret_locator_metadata(
    host: LaneHost,
) -> None:
    instance_write = await host.http.patch(
        "/ui-api/v1/settings/instance/secrets/LOCATOR_TOKEN",
        json={"decision": "bind", "value": _SECRET_PLAINTEXT},
        headers=headers("secrets-locator-write", "secrets-locator-write-key"),
    )
    assert instance_write.status_code == 200, instance_write.text

    document = await host.http.get(
        "/ui-api/v1/settings/instance",
        params=_RUNTIME_MODE,
        headers=headers("secrets-locator-read"),
    )

    locators = _field(document.json(), "secrets.locators")
    written = next(
        entry
        for entry in as_list(locators["local_value"], description="local_value")
        if entry["key"] == "LOCATOR_TOKEN"
    )

    assert document.status_code == 200, document.text
    instance_document = DashboardScopedSettingsDocumentView.model_validate(
        document.json()
    )
    assert instance_document.scope is OwnerScopeKind.INSTANCE
    assert instance_document.context_id is None
    assert instance_document.revision is None
    assert set(written) == {
        "key",
        "origin",
        "configured",
        "source",
        "local_decision",
        "effective_source",
    }
    assert written["configured"] is True
    assert written["source"] == "instance"
    instance_locator = SecretLocatorView.model_validate(written)
    assert instance_locator.origin is None
    assert instance_locator.local_decision is SecretLocalDecision.BIND
    assert instance_locator.effective_source is ConfigValueSource.INSTANCE
    assert _SECRET_PLAINTEXT not in document.text

    personal_response = await host.http.get(
        "/ui-api/v1/personal-context", headers=headers("secrets-locator-personal")
    )
    assert personal_response.status_code == 200, personal_response.text
    personal = DashboardPersonalContextView.model_validate(personal_response.json())
    context_path = f"/ui-api/v1/contexts/{personal.context_id}"
    before_context = await _document(
        host, f"{context_path}/settings", request_id="secrets-locator-context-before"
    )
    before_native_document = DashboardScopedSettingsDocumentView.model_validate(
        before_context
    )
    assert before_native_document.revision is not None
    context_write = await host.http.patch(
        f"{context_path}/secrets/CONTEXT_LOCATOR_TOKEN",
        json={
            "expected_revision": before_context["revision"],
            "decision": "bind",
            "value": _SECRET_PLAINTEXT,
        },
        headers=headers(
            "secrets-locator-context-write", "secrets-locator-context-write-key"
        ),
    )
    assert context_write.status_code == 200, context_write.text
    context_document = await host.http.get(
        f"{context_path}/settings", headers=headers("secrets-locator-context-read")
    )
    assert context_document.status_code == 200, context_document.text
    native_document = DashboardScopedSettingsDocumentView.model_validate(
        context_document.json()
    )
    assert native_document.scope is OwnerScopeKind.CONTEXT
    assert native_document.context_id == personal.context_id
    assert native_document.revision is not None
    assert native_document.revision == before_native_document.revision + 1
    context_locators = _field(context_document.json(), "secrets.locators")
    context_written = next(
        entry
        for entry in as_list(context_locators["local_value"], description="local_value")
        if entry["key"] == "CONTEXT_LOCATOR_TOKEN"
    )
    assert set(context_written) == set(written)
    context_locator = SecretLocatorView.model_validate(context_written)
    assert context_locator.origin == ContextRevision(
        context_id=personal.context_id, revision=native_document.revision
    )
    assert context_locator.configured is True
    assert context_locator.source is ConfigValueSource.CONTEXT
    assert context_locator.local_decision is SecretLocalDecision.BIND
    assert context_locator.effective_source is ConfigValueSource.CONTEXT
    assert _SECRET_PLAINTEXT not in context_write.text
    assert _SECRET_PLAINTEXT not in context_document.text


@pytest.mark.asyncio(loop_scope="session")
async def test_credentials_never_appear_in_setup_health_or_error_responses(
    tmp_path: Path,
) -> None:
    # The setup write replaces the Instance's models, so this test owns its root.
    async with open_shared_lane_host(tmp_path / "instance") as host:
        await host.http.post(
            "/ui-api/v1/setup/config",
            json={
                "models": {
                    "default_model_id": "redacted/model",
                    "models": [
                        {
                            "model_id": "redacted/model",
                            "model_name": "redacted",
                            "protocol": "anthropic",
                            "api_key": _SECRET_PLAINTEXT,
                        }
                    ],
                }
            },
            headers=headers("redaction-setup-write", "redaction-setup-write-key"),
        )

        setup_config = await host.http.get(
            "/ui-api/v1/setup/config", headers=headers("redaction-setup-read")
        )
        health = await host.http.get(
            "/ui-api/v1/health", headers=headers("redaction-health")
        )
        failure = await host.http.get(
            "/ui-api/v1/contexts/absent-context/settings",
            params=_RUNTIME_MODE,
            headers=headers("redaction-failure"),
        )
        settings_document = await host.http.get(
            "/ui-api/v1/settings/instance",
            params=_RUNTIME_MODE,
            headers=headers("redaction-settings"),
        )

        entry = setup_config.json()["models"]["models"][0]

        assert setup_config.status_code == 200
        assert failure.status_code == 404
        assert failure.json()["detail"]["code"] == "not_found"
        assert entry["api_key_ref"]
        assert _SECRET_PLAINTEXT not in setup_config.text
        assert _SECRET_PLAINTEXT not in health.text
        assert _SECRET_PLAINTEXT not in failure.text
        assert _SECRET_PLAINTEXT not in settings_document.text


_FRESH_SETUP = "fresh-root-setup-phases"


def _response(response: httpx.Response) -> JsonObject:
    return {"status": response.status_code, "json": response.json()}


async def _fresh_root_setup(root: Path) -> JsonObject:
    """One fresh Instance, read in order.

    A failed connectivity probe comes first, while nothing is configured;
    then saved model settings without completion; then an explicit completion
    whose default model cannot answer.
    """
    fresh_root = root / "instance"
    fresh_root.mkdir(parents=True, exist_ok=True)

    async with open_shared_lane_host(fresh_root) as fresh:
        rejected = await fresh.http.post(
            "/ui-api/v1/setup/provider/test",
            json={
                "model_entry": {
                    "model_id": "unreachable/model",
                    "model_name": "unreachable/model",
                    "protocol": "anthropic",
                    "api_key": None,
                    "stream": True,
                    "args": {},
                },
            },
            headers=headers("setup-connect-test", "setup-connect-test-key"),
        )
        connect_config = await fresh.http.get(
            "/ui-api/v1/setup/config", headers=headers("setup-connect-config")
        )
        connect_status = await fresh.http.get(
            "/ui-api/v1/setup/status", headers=headers("setup-connect-status")
        )

        initial = await fresh.http.get(
            "/ui-api/v1/setup/status", headers=headers("setup-phase-initial")
        )
        await fresh.http.post(
            "/ui-api/v1/setup/config",
            json={
                "models": {
                    "default_model_id": "phase/model",
                    "models": [
                        {
                            "model_id": "phase/model",
                            "model_name": "phase",
                            "protocol": "anthropic",
                            "api_key": _SECRET_PLAINTEXT,
                        }
                    ],
                },
            },
            headers=headers("setup-phase-write", "setup-phase-write-key"),
        )
        configured = await fresh.http.get(
            "/ui-api/v1/setup/status", headers=headers("setup-phase-configured")
        )
        settings = await fresh.http.get(
            "/ui-api/v1/settings/instance",
            params=_RUNTIME_MODE,
            headers=headers("setup-phase-settings"),
        )

        saved = await fresh.http.post(
            "/ui-api/v1/setup/config",
            json={
                "models": {
                    "default_model_id": "local/model",
                    "models": [
                        {
                            "model_id": "local/model",
                            "model_name": "local/model",
                            "protocol": "openai",
                            "api_base": "http://127.0.0.1:1/v1",
                            "api_key": "local-test-credential",  # pragma: allowlist secret
                            "stream": False,
                        }
                    ],
                }
            },
            headers=headers("setup-completion-save", "setup-completion-save-key"),
        )
        completed = await fresh.http.post(
            "/ui-api/v1/setup/complete",
            headers=headers("setup-completion-probe", "setup-completion-probe-key"),
        )
        completion_status = await fresh.http.get(
            "/ui-api/v1/setup/status", headers=headers("setup-completion-status")
        )

    return {
        "connectivity": {
            "rejected": _response(rejected),
            "config": _response(connect_config),
            "status": _response(connect_status),
        },
        "phase": {
            "initial": _response(initial),
            "configured": _response(configured),
            "settings": _response(settings),
        },
        "completion": {
            "saved": _response(saved),
            "completed": _response(completed),
            "status": _response(completion_status),
        },
    }


async def _fresh_setup_reads(
    module_temp_root: Path, facet: str
) -> dict[str, dict[str, object]]:
    observation = await observed_once(
        module_temp_root,
        _FRESH_SETUP,
        lambda attempt_root: _fresh_root_setup(attempt_root),
    )
    reads = as_dict(observation[facet], description=facet)
    return {
        name: as_dict(read, description=f"{facet}.{name}")
        for name, read in reads.items()
    }


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.xdist_group(_FRESH_SETUP)
async def test_saving_model_settings_does_not_complete_setup(
    host: LaneHost,
    module_temp_root: Path,
) -> None:
    del host
    reads = await _fresh_setup_reads(module_temp_root, "phase")
    initial, configured = reads["initial"], reads["configured"]

    assert initial["status"] == 200
    assert initial["json"] == {"phase": "not_started"}
    assert configured["status"] == 200
    assert configured["json"] == {"phase": "not_started"}
    settings_keys = {
        field["key"]
        for field in as_list(
            as_dict(reads["settings"]["json"], description="settings")["fields"],
            description="fields",
        )
    }
    assert "profile.locale" not in settings_keys


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.xdist_group(_FRESH_SETUP)
async def test_explicit_setup_completion_requires_real_default_model_inference(
    host: LaneHost,
    module_temp_root: Path,
) -> None:
    del host
    reads = await _fresh_setup_reads(module_temp_root, "completion")
    completed = as_dict(reads["completed"]["json"], description="completed")

    assert reads["saved"]["status"] == 200
    assert reads["completed"]["status"] == 200
    assert completed["completed"] is False
    assert completed["phase"] == "not_started"
    assert reads["status"]["json"] == {"phase": "not_started"}


@pytest.mark.asyncio(loop_scope="session")
async def test_provider_auth_modes_come_from_capabilities_and_reject_removed_strings(
    host: LaneHost,
) -> None:
    inferred = await host.http.post(
        "/ui-api/v1/setup/provider/test",
        json={
            "model_entry": {
                "model_id": "claude-sonnet",
                "model_name": "claude-sonnet",
                "protocol": "claude_code",
                "stream": True,
                "args": {},
            }
        },
        headers=headers("setup-auth-inferred", "setup-auth-inferred-key"),
    )
    removed_string = await host.http.post(
        "/ui-api/v1/setup/provider/test",
        json={
            "model_entry": {
                "model_id": "claude-sonnet",
                "model_name": "claude-sonnet",
                "protocol": "anthropic",
                "stream": True,
                "args": {},
            },
            "auth_mode": "claude_code_subscription",
        },
        headers=headers("setup-auth-removed", "setup-auth-removed-key"),
    )

    assert inferred.status_code == 200
    assert inferred.json()["ok"] is False
    assert inferred.json()["protocol"] == "claude_code"
    assert inferred.json()["message"]
    assert removed_string.status_code == 400
    rejected = removed_string.json()["detail"]
    assert rejected["code"] == "validation"
    assert rejected["detail"]["issues"] == [
        {"location": ["body", "auth_mode"], "category": "enum"}
    ]


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.xdist_group(_FRESH_SETUP)
async def test_failed_connectivity_never_makes_credentials_authoritative(
    host: LaneHost,
    module_temp_root: Path,
) -> None:
    del host
    reads = await _fresh_setup_reads(module_temp_root, "connectivity")
    rejected = as_dict(reads["rejected"]["json"], description="rejected")

    assert reads["rejected"]["status"] == 200
    assert rejected["ok"] is False
    assert reads["config"]["json"] == {"models": None}
    assert reads["status"]["json"] == {"phase": "not_started"}


@pytest.mark.asyncio(loop_scope="session")
async def test_expired_interactive_im_sessions_return_contextual_not_found(
    host: LaneHost,
) -> None:
    unknown_session = await host.http.get(
        "/ui-api/v1/plugins/feishu/im/sessions/expired-session",
        headers=headers("setup-session-status"),
    )
    unknown_events = await host.http.get(
        "/ui-api/v1/plugins/feishu/im/session-events/expired-session",
        headers=headers("setup-session-events"),
    )

    assert unknown_session.status_code == 404
    assert unknown_session.json()["detail"]["code"] == "not_found"
    assert "expired-session" in unknown_session.json()["detail"]["message"]
    assert unknown_events.status_code == 404
    assert unknown_events.json()["detail"]["code"] == "not_found"


@pytest.mark.asyncio(loop_scope="session")
async def test_public_setup_views_expose_declared_capability_without_secret_values(
    host: LaneHost,
) -> None:
    contract = await host.http.get(
        "/ui-api/v1/plugins/feishu/im/contract",
        headers=headers("setup-contract"),
    )

    body = contract.json()
    secret_fields = [field for field in body["fields"] if field["secret"]]

    assert contract.status_code == 200
    assert body["platform"] == "feishu"
    assert body["setup_mode"] in {"qr", "manual", "token"}
    assert isinstance(body["startup_supported"], bool)
    assert secret_fields
    for field in body["fields"]:
        assert {"en", "zh-CN"} <= field["label"].keys()
        assert {"en", "zh-CN"} <= field["helper"].keys()
        assert set(field) == {
            "key",
            "label",
            "required",
            "secret",
            "advanced",
            "system_written",
            "helper",
            "source_url",
            "validation_hint",
        }
    assert _SECRET_PLAINTEXT not in contract.text


pytestmark = pytest.mark.contract_family("public.api")


@pytest.mark.asyncio(loop_scope="session")
async def test_provider_request_validation_is_safe_and_decodes_as_a_problem(
    host: LaneHost,
) -> None:
    responses = []
    for private_value in ("private-input-one", "private-input-two"):
        responses.append(
            await host.http.post(
                "/ui-api/v1/setup/provider/test",
                json={
                    "model_entry": {
                        "model_id": "validation-only",
                        "model_name": "validation-only",
                        "protocol": "claude-code",
                        "api_key": {"private": private_value},
                    },
                    "auth_mode": private_value,
                },
                headers=headers(
                    "safe-provider-validation", "safe-provider-validation-key"
                ),
            )
        )
    first, second = responses
    assert first.status_code == second.status_code == 400
    assert first.json() == second.json()
    problem = RemoteProblemEnvelope.model_validate_json(first.content).detail
    assert problem.code.value == "validation"
    assert (
        str(problem.request_id)
        == first.headers["X-Request-ID"]
        == "safe-provider-validation"
    )
    assert problem.detail is not None
    assert problem.detail.model_dump(mode="json") == {
        "refusal": "request_validation",
        "issues": [
            {"location": ["body", "model_entry", "api_key"], "category": "string_type"},
            {"location": ["body", "auth_mode"], "category": "enum"},
        ],
    }
    missing_identity = await host.http.post(
        "/ui-api/v1/setup/provider/test",
        json={"auth_mode": "invalid-mode"},
        headers={"X-Request-ID": "missing-identity-first"},
    )
    assert missing_identity.status_code == 400
    missing_problem = RemoteProblemEnvelope.model_validate_json(
        missing_identity.content
    ).detail
    assert missing_problem.message == "Idempotency-Key must be a non-empty string."
    assert missing_problem.detail is None
