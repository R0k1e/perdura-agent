from __future__ import annotations

import json
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from helpers.host_context_observation import wait_for_personal_context
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, open_test_http_sync_client
from perdura.bootstrap import application_host
from perdura.infra.plugin.package_archive import (
    CanonicalPluginPackage,
    read_plugin_package_contents,
)
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.runtime.builtin_plugin_packages import (
    canonical_builtin_plugin_packages,
    open_builtin_plugin_package_snapshot,
)
from perdura.primitive.object_identity import ObjectKind, is_short_object_id


def test_plugin_http_catalog_binding_and_mutation_contracts(tmp_path: Path) -> None:
    app = create_test_http_app(tmp_path / "instance")

    with open_test_http_sync_client(app) as client:
        catalog_response = client.get("/ui-api/v1/plugins/catalog")
        assert catalog_response.status_code == 200
        catalog = catalog_response.json()
        packages = {item["name"]: item for item in catalog["packages"]}
        assert {"plugin", "tool-web", "tool-shell"} <= packages.keys()
        assert packages["tool-web"]["versions"][0]["artifact_location"] == "builtin"
        assert packages["tool-web"]["latest_version"] == "0.1.0"
        builtin_versions = {
            item["name"]: tuple(
                version["version"]
                for version in item["versions"]
                if version["artifact_location"] == "builtin"
            )
            for item in catalog["packages"]
        }
        shipped_names = {
            str(package.manifest.name)
            for package in canonical_builtin_plugin_packages()
        }
        assert builtin_versions == {name: ("0.1.0",) for name in shipped_names}
        assert {binding["version"] for binding in catalog["bindings"]["instance"]} == {
            "0.1.0"
        }
        weixin_response = client.get("/ui-api/v1/plugins/weixin/0.1.0/detail")
        assert weixin_response.status_code == 200, weixin_response.text
        assert {
            (dependency["name"], dependency["version"])
            for dependency in weixin_response.json()["plugin_dependencies"]
        } == {("im", packages["im"]["latest_version"])}

        instance_names = {
            binding["name"] for binding in catalog["bindings"]["instance"]
        }
        assert {"plugin", "tool-web", "tool-shell"} <= instance_names
        portal = client.portal
        if portal is None:
            raise RuntimeError("The HTTP client has no active Host lifespan portal")
        ready_owner = portal.call(
            wait_for_personal_context, host_server_state(app).services
        )
        personal_response = client.get("/ui-api/v1/personal-context")
        assert personal_response.status_code == 200, personal_response.text
        context_id = personal_response.json()["context_id"]
        assert context_id == str(ready_owner)
        context_plugins = client.get(f"/ui-api/v1/contexts/{context_id}/plugins")
        assert context_plugins.status_code == 200, context_plugins.text
        observed = context_plugins.json()
        assert observed["context_id"] == context_id
        assert observed["read_only"] is False
        bound = client.patch(
            f"/ui-api/v1/contexts/{context_id}/plugins/tool-web/binding",
            json={
                "expected_revision": observed["revision"],
                "decision": "bind",
                "version": "0.1.0",
            },
            headers={"Idempotency-Key": "native-plugin-catalog-binding"},
        )
        assert bound.status_code == 200, bound.text
        binding = next(
            item for item in bound.json()["bindings"] if item["name"] == "tool-web"
        )
        assert binding["local_binding"]["name"] == "tool-web"
        assert binding["local_binding"]["version"] == "0.1.0"
        assert binding["origin"]["context_id"] == context_id
        assert binding["disabled"] is False
        scoped_config = client.get(
            f"/ui-api/v1/contexts/{context_id}/plugins/tool-web/config"
        )
        assert scoped_config.status_code == 200, scoped_config.text
        assert scoped_config.json()["context_id"] == context_id
        assert scoped_config.json()["config"]["owner_kind"] == "context"
        assert scoped_config.json()["config"]["owner_id"] == context_id
        missing_context_response = client.get(
            "/ui-api/v1/contexts/missing-context/plugins"
        )
        assert missing_context_response.status_code == 404
        assert missing_context_response.json()["detail"] == {
            "code": "not_found",
            "message": "Context does not exist.",
            "detail": {"context_id": "missing-context"},
            "request_id": missing_context_response.headers["X-Request-ID"],
        }

        config_response = client.get("/ui-api/v1/plugins/tool-web/0.1.0/config")
        assert config_response.status_code == 200
        config = config_response.json()
        assert config["name"] == "tool-web"
        assert config["version"] == "0.1.0"
        assert config["read_only"] is False
        assert config["config_state"] == "not_required"
        assert client.get("/ui-api/v1/plugins/tool-web/config").status_code == 405

        ports_response = client.get("/ui-api/v1/plugins/tool-web/ports")
        assert ports_response.status_code == 200
        assert ports_response.json()["plugin_name"] == "tool-web"

        options_response = client.get("/ui-api/v1/plugins/options")
        assert options_response.status_code == 200
        assert "playwright_chromium" in options_response.json()["browser_backends"]

        connections_response = client.get("/ui-api/v1/plugins/im/connections")
        assert connections_response.status_code == 200
        assert connections_response.json() == []

        activate_response = client.post(
            "/ui-api/v1/plugins/tool-web/0.1.0/activate",
            params={"scope": "instance"},
            headers={"Idempotency-Key": "activate-tool-web"},
        )
        assert activate_response.status_code == 200, activate_response.text
        activated = activate_response.json()
        assert activated == {
            "name": "tool-web",
            "version": "0.1.0",
            "scope": "instance",
            "status": "active",
            "activation_message_id": activated["activation_message_id"],
        }
        assert is_short_object_id(
            activated["activation_message_id"], ObjectKind.MESSAGE
        )
        active_catalog = client.get("/ui-api/v1/plugins/catalog").json()
        assert "tool-web" in {
            binding["name"] for binding in active_catalog["bindings"]["instance"]
        }

        deactivate_response = client.post(
            "/ui-api/v1/plugins/tool-web/deactivate",
            params={"scope": "instance"},
            headers={"Idempotency-Key": "deactivate-tool-web"},
        )
        # Every start binds each Builtin, so its Instance binding stays.
        assert deactivate_response.status_code == 409
        held = client.get("/ui-api/v1/plugins/catalog").json()
        assert "tool-web" in {
            binding["name"] for binding in held["bindings"]["instance"]
        }

        remove_response = client.delete(
            "/ui-api/v1/plugins/tool-web/0.1.0",
            headers={"Idempotency-Key": "remove-builtin-tool-web"},
        )
        # Refusal is a domain outcome, not a transport failure: the caller gets the
        # structured reason rather than an error envelope carrying formatted text.
        assert remove_response.status_code == 200
        assert remove_response.json() == {
            "name": "tool-web",
            "version": "0.1.0",
            "refusal": {"kind": "builtin"},
        }

        for removed_path in (
            "/ui-api/v1/plugins/hub",
            "/ui-api/v1/plugins/tool-web/status",
            "/ui-api/v1/plugins/pages/backend?plugin_name=tool-web",
            "/ui-api/v1/plugins/rescan",
        ):
            assert client.get(removed_path).status_code in {404, 405}


def test_plugin_detail_covers_every_surface_category_and_confines_asset_reads(
    tmp_path: Path,
) -> None:
    app = create_test_http_app(tmp_path / "instance")

    with open_test_http_sync_client(app) as client:
        detail_response = client.get("/ui-api/v1/plugins/tool-web/0.1.0/detail")
        assert detail_response.status_code == 200, detail_response.text
        detail = detail_response.json()
        assert detail["name"] == "tool-web"
        assert detail["version"] == "0.1.0"

        # Static, manifest-derived categories: always populated once the package
        # is loaded, independent of any Context or Instance binding.
        assert {item["name"] for item in detail["message_definitions"]} == {
            "plugin.tool-web.tool_result"
        }

        # A definition states what the Message carries, not just that it exists.
        definition = detail["message_definitions"][0]
        assert definition["scope"] == "context"
        assert definition["schema_version"] == 1
        fields = {field["name"]: field for field in definition["top_level_fields"]}
        assert set(fields) == {
            "operation_id",
            "tool_name",
            "result",
            "error",
        }
        assert fields["operation_id"]["type"] == "string"
        assert fields["operation_id"]["required"] is True
        assert fields["error"]["required"] is False
        # A nested model reaches the row as its name and its fields exactly once.
        assert fields["error"]["type"] == "SyscallError | null"
        nested = {model["name"] for model in definition["nested_models"]}
        assert {"SyscallError", "SyscallResult"} <= nested
        syscall_error = next(
            model
            for model in definition["nested_models"]
            if model["name"] == "SyscallError"
        )
        assert "code" in {field["name"] for field in syscall_error["fields"]}

        # Runtime categories declared by the package's own register(ctx): loaded
        # into the live registry at Host startup, not gated by activation.
        tool_names = {tool["name"] for tool in detail["tools"]}
        assert {"search", "request", "download"} <= tool_names
        download_tool = next(
            tool for tool in detail["tools"] if tool["name"] == "download"
        )
        assert download_tool["signature"].startswith("web.download(")
        assert download_tool["return_kind"] == "async_handle"
        assert download_tool["handle_type"] == "WebDownloadHandle"

        handle_types = {handle["handle_type"] for handle in detail["handles"]}
        assert "WebDownloadHandle" in handle_types
        download_handle = next(
            handle
            for handle in detail["handles"]
            if handle["handle_type"] == "WebDownloadHandle"
        )
        assert download_handle["lifecycle_kind"] == "resource"
        assert {protocol["kind"] for protocol in download_handle["protocols"]} >= {
            "async_result",
            "cancellable",
        }
        serialized_methods = [
            *download_handle["custom_methods"],
            *[
                protocol["method"]
                for protocol in download_handle["protocols"]
                if protocol.get("method") is not None
            ],
        ]
        # The download is read by awaiting the Handle itself, so its result
        # protocol names no reader method; cancel() is the one it serializes.
        (async_result,) = [
            protocol
            for protocol in download_handle["protocols"]
            if protocol["kind"] == "async_result"
        ]
        assert async_result.get("method") is None
        assert [method["signature"] for method in serialized_methods] == [
            "async def cancel() -> ControlStatusDict"
        ]

        # A plugin declaring no Hook/Provider/Memory surface reports it as an
        # empty tuple/null, not an error — the category still round-trips.
        assert detail["hooks"] == []
        assert detail["providers"] == []
        assert detail["memory"] is None
        assert detail["skills"] == []
        assert detail["data_plane"] == {"contributions": []}

        missing_response = client.get("/ui-api/v1/plugins/does-not-exist/9.9.9/detail")
        assert missing_response.status_code == 404

        asset_response = client.get(
            "/ui-api/v1/plugins/tool-web/0.1.0/asset",
            params={"path": "plugin.json"},
        )
        assert asset_response.status_code == 200, asset_response.text
        assert json.loads(asset_response.content)["name"] == "tool-web"

        traversal_response = client.get(
            "/ui-api/v1/plugins/tool-web/0.1.0/asset",
            params={"path": "../../../../../etc/passwd"},
        )
        assert traversal_response.status_code in {403, 404}

        missing_asset_response = client.get(
            "/ui-api/v1/plugins/tool-web/0.1.0/asset",
            params={"path": "no-such-file.txt"},
        )
        assert missing_asset_response.status_code == 404

        missing_package_asset_response = client.get(
            "/ui-api/v1/plugins/does-not-exist/9.9.9/asset",
            params={"path": "plugin.json"},
        )
        assert missing_package_asset_response.status_code == 404


def test_plugin_detail_skill_files_are_exactly_the_package_members(
    tmp_path: Path,
) -> None:
    """The Skill listing and the exported package agree on what the package holds.

    `llm-wiki` no longer ships a Skill. `plugin` does, under `skills/`.
    """

    app = create_test_http_app(tmp_path / "instance")

    with open_test_http_sync_client(app) as client:
        detail_response = client.get("/ui-api/v1/plugins/llm-wiki/0.1.0/detail")
        assert detail_response.status_code == 200, detail_response.text
        detail = detail_response.json()
        assert detail["skills"] == []

        plugin_detail = client.get("/ui-api/v1/plugins/plugin/0.1.0/detail")
        assert plugin_detail.status_code == 200, plugin_detail.text
        plugin_skills = plugin_detail.json()["skills"]
        assert len(plugin_skills) == 1
        skill = plugin_skills[0]
        assert skill["declaration"]["name"] == "plugin-authoring"
        assert skill["declaration"]["entrypoint"] == "skills/plugin-authoring/SKILL.md"

        listed_paths = [entry["path"] for entry in skill["files"]]
        assert listed_paths == [
            "skills/plugin-authoring/SKILL.md",
            "skills/plugin-authoring/references/ui-design.md",
        ]

        # Build products are not package members, so they cannot be listed even
        # when the interpreter has just written them next to the source.
        assert not [path for path in listed_paths if "__pycache__" in path]
        assert not [path for path in listed_paths if path.endswith(".pyc")]

        # Every entry carries a real size, so the UI never has to guess one.
        assert all(entry["size"] >= 0 for entry in skill["files"])

        # Skill files are a canonical subset; the archive retains the complete
        # package member list, including plugin.json and runtime sources.
        package_response = client.get("/ui-api/v1/plugins/llm-wiki/0.1.0/package")
        assert package_response.status_code == 200, package_response.text
        with ZipFile(BytesIO(package_response.content)) as archive:
            exported_paths = [
                info.filename for info in archive.infolist() if not info.is_dir()
            ]
        canonical = next(
            package
            for package in canonical_builtin_plugin_packages()
            if package.manifest.name == "llm-wiki"
        )
        members = read_plugin_package_contents(
            canonical.content, expected_digest=canonical.content_digest
        )
        assert sorted(exported_paths) == sorted(path for path, _ in members.entries)

        # A listed member is readable.
        member_response = client.get(
            "/ui-api/v1/plugins/llm-wiki/0.1.0/asset",
            params={"path": "plugin.json"},
        )
        assert member_response.status_code == 200, member_response.text
        assert b"llm-wiki" in member_response.content

        # A non-member inside the same root is refused rather than served as
        # text: the readable set and the listed set are one set.
        non_member_response = client.get(
            "/ui-api/v1/plugins/llm-wiki/0.1.0/asset",
            params={"path": "__pycache__/plugin.cpython-313.pyc"},
        )
        assert non_member_response.status_code == 404


def test_plugin_catalog_surfaces_read_in_declaration_order(tmp_path: Path) -> None:
    """The surface list a reader sees is the taxonomy's own order, not the alphabet.

    `llm-wiki` no longer declares a Skill. Its tool surface still precedes
    memory, and the alphabet would invert that pair.
    """

    app = create_test_http_app(tmp_path / "instance")

    with open_test_http_sync_client(app) as client:
        catalog_response = client.get("/ui-api/v1/plugins/catalog")
        assert catalog_response.status_code == 200, catalog_response.text
        catalog = catalog_response.json()

        outline = [
            "tool",
            "skill",
            "memory",
            "data_plane",
            "message_guide",
            "hook",
            "provider",
            "im",
            "ui",
            "port",
            "config",
            "filesystem_plane",
        ]
        rank = {surface: index for index, surface in enumerate(outline)}

        surface_lists = [
            version["surfaces"]
            for package in catalog["packages"]
            for version in package["versions"]
        ]
        assert surface_lists
        for surfaces in surface_lists:
            assert set(surfaces) <= set(outline)
            assert surfaces == sorted(surfaces, key=rank.__getitem__)

        llm_wiki = next(
            package for package in catalog["packages"] if package["name"] == "llm-wiki"
        )
        llm_wiki_surfaces = llm_wiki["versions"][0]["surfaces"]
        assert {"tool", "memory"} <= set(llm_wiki_surfaces)
        assert llm_wiki_surfaces.index("tool") < llm_wiki_surfaces.index("memory")


def test_plugin_provider_capability_projects_callables_as_boolean_bits(
    tmp_path: Path,
) -> None:
    """A capability's callables cannot cross the contract; their presence can.

    `claude_code_provider` declares a search executor, a model lister, and an
    auth status provider, so all three bits answer yes for it.
    """

    app = create_test_http_app(tmp_path / "instance")

    with open_test_http_sync_client(app) as client:
        detail_response = client.get(
            "/ui-api/v1/plugins/claude-code-provider/0.1.0/detail"
        )
        assert detail_response.status_code == 200, detail_response.text
        detail = detail_response.json()

        capabilities = [
            capability
            for provider in detail["providers"]
            for capability in provider["capabilities"]
        ]
        assert capabilities
        capability = next(
            item for item in capabilities if item["provider_name"] == "claude-code"
        )

        assert capability["supports_server_side_search"] is True
        assert capability["provides_model_listing"] is True
        assert capability["provides_auth_status"] is True


def test_plugin_port_listing_carries_scope_and_activation_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "port-source" / "inspector"
    extension = source / "dev.perdura"
    extension.mkdir(parents=True)
    (source / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": "inspector",
                "version": "1.0.0",
                "description": "Port listing fixture",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                    }
                },
            }
        )
    )
    (extension / "plugin.py").write_text(
        "from perdura.abi.plugin.declaration_document import PluginPortSurfaceDocument\n"
        "from perdura.abi.plugin.port import PluginPort, PluginPortAuth, PluginPortScope, PluginPortActivationPolicy\n"
        "def register(ctx):\n"
        "    ctx.declare_port_surface(PluginPortSurfaceDocument(ports=(PluginPort(name='inspector.read', input_schema_ref='InspectRequest', output_schema_ref='InspectResponse', auth_mode=PluginPortAuth.HOST_BRIDGE_TOKEN, scope=PluginPortScope.INSTANCE, activation_policy=PluginPortActivationPolicy.SYSTEM),)))\n"
    )

    @contextmanager
    def fixture_snapshot(
        package_roots: PluginPackageRootStore,
        packages: tuple[CanonicalPluginPackage, ...],
    ):
        with open_builtin_plugin_package_snapshot(package_roots, packages) as current:
            with open_builtin_plugin_package_snapshot(
                package_roots, packages=canonical_builtin_plugin_packages(source.parent)
            ) as extra:
                yield (*current, *extra)

    monkeypatch.setattr(
        application_host, "open_builtin_plugin_package_snapshot", fixture_snapshot
    )
    app = create_test_http_app(tmp_path / "instance")
    with open_test_http_sync_client(app) as client:
        response = client.get("/ui-api/v1/plugins/inspector/ports")
        assert response.status_code == 200, response.text
        (query_port,) = response.json()["ports"]
        assert query_port["scope"] == "instance"
        assert query_port["activation_policy"] == "system"
        assert query_port["auth_mode"] == "host_bridge_token"
        assert query_port["input_schema_ref"] == "InspectRequest"


def test_plugin_detail_declares_no_filesystem_plane_for_a_shipped_package(
    tmp_path: Path,
) -> None:
    """No shipped package copies files into an owner root any more.

    Job Memory was the last one, and it is a Job fact rather than a Plugin
    delivery. The surface itself remains, exercised by
    `examples/plugins/example_filesystem_plane`.
    """

    app = create_test_http_app(tmp_path / "instance")

    with open_test_http_sync_client(app) as client:
        detail_response = client.get("/ui-api/v1/plugins/llm-wiki/0.1.0/detail")
        assert detail_response.status_code == 200, detail_response.text

        assert detail_response.json()["filesystem"] == []


def test_plugin_detail_lists_memory_provider_and_message_guide(
    tmp_path: Path,
) -> None:
    """The native package retains its provider and registered guide identity."""

    app = create_test_http_app(tmp_path / "instance")

    with open_test_http_sync_client(app) as client:
        detail_response = client.get("/ui-api/v1/plugins/llm-wiki/0.1.0/detail")
        assert detail_response.status_code == 200, detail_response.text
        detail = detail_response.json()

        memory = detail["memory"]
        assert memory is not None
        assert memory["provider_name"]
        # Guide registration identity remains stable across wording changes.
        guides = detail["message_guides"]
        assert [(guide["target"], guide["contributor_id"]) for guide in guides] == [
            ("plugin.llm-wiki.tool_result", "memory-search-zero-hits")
        ]


pytestmark = pytest.mark.contract_family("runtime.plugins")
