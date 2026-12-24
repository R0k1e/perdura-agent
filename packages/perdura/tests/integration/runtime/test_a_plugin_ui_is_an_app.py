"""A Plugin UI is an app of the workspace that binds it, through a real Host."""

from __future__ import annotations

import io
import json
import os
import shutil
import zipfile
from base64 import b64decode
from collections.abc import Callable
from pathlib import Path

import anyio
import httpx
import pytest
from fastapi.testclient import TestClient
from helpers.bubblewrap_sources import record_launch_sources
from helpers.host_state import host_server_state
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    open_test_http_sync_client,
)
from helpers.queued_inference import scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.served_http_app import serve_http_app, served_app_client
from helpers.subprocess_environment import node_executable, subprocess_environment
from perdura.abi.execution.plugin_operations import PluginAppTemplate
from perdura.abi.execution.syscall import AppPortOperationOrigin, OperationOutcome
from perdura.abi.plugin.resource import MediaType
from perdura.abi.plugin.ui import (
    APP_PAGE_MAX_FILE_BYTES,
    APP_PAGE_MAX_FILES,
    APP_PAGE_MAX_TOTAL_BYTES,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.app_command_ports import (
    APP_OUTPUT_BYTES,
    APP_REQUEST_BYTES,
    AppPortProblem,
    AppPortProblemCode,
    AppShellInvocation,
    AppShellOutput,
)
from perdura.app.plugin_host.validation import RuleSeverity, ValidationTarget
from perdura.app.plugin_scaffold import (
    PluginScaffold,
    PluginScaffoldCapability,
    PluginScaffoldRequest,
    render_plugin_scaffold,
)
from perdura.app.recorded_operation import RecordedOperationRecovery
from perdura.infra.persistence.context.layout import context_app_data_dir
from perdura.infra.plugin.package_archive import build_canonical_plugin_package
from perdura.infra.plugin.validator import validate_plugin
from perdura.infra.runtime.execution.context_shell_executor import (
    ContextShellExecutor,
)
from perdura.infra.runtime.sandbox.shell import PersistentShell
from perdura.kernel.instance.plugin_commands import (
    ADMIT_INSTANCE_PLUGIN,
    AdmitInstancePlugin,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
)
from returns.result import Failure, Result, Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("public.api")

_NAME = "ledger"
_VERSION = "1.0.0"


class StarterCommandRunner:
    """Run only this test's generated scripts outside the production shell binding."""

    def __init__(self, instance: Path) -> None:
        self.instance = instance
        self.scripts: dict[PluginContentDigest, Path] = {}

    @local_launch_effect(
        LaunchEffect.PREPARED_RUNTIME,
        reason="Run only fixed starter test fixtures through the prepared uv interpreter.",
    )
    async def run_one_invocation(
        self, invocation: AppShellInvocation
    ) -> Result[AppShellOutput, AppPortProblem]:
        script = self.scripts[invocation.origin.content_digest]
        data_dir = context_app_data_dir(
            self.instance, invocation.origin.context_id, invocation.origin.name
        )
        data_dir.mkdir(parents=True, exist_ok=True)
        arguments = invocation.bind_placement(script=script, data_dir=data_dir)
        uv = shutil.which("uv")
        if uv is None or not isinstance(arguments.input, str):
            raise ValueError(
                "Starter fixture requires the prepared uv runtime and JSON input"
            )
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            result = await anyio.run_process(
                [
                    uv,
                    "run",
                    "--no-sync",
                    "--no-python-downloads",
                    "python",
                    str(script),
                ],
                input=arguments.input.encode(),
                check=False,
                env={
                    **subprocess_environment(),
                    **{
                        name: value
                        for name, value in arguments.env
                        if isinstance(value, str)
                    },
                },
            )
        return Success(
            AppShellOutput(exit_code=result.returncode, stdout=result.stdout)
        )


def _write_source(root: Path) -> Path:
    (root / "dev.perdura").mkdir(parents=True)
    (root / "dashboard").mkdir()
    (root / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": _NAME,
                "version": _VERSION,
                "description": "A ledger a workspace keeps for its person.",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                        "ui": {"icon": "wallet", "path": "dashboard/index.html"},
                    }
                },
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    (root / "dev.perdura" / "plugin.py").write_text(
        "def register(ctx):\n    return None\n", encoding="utf-8"
    )
    (root / "dashboard" / "index.html").write_text(
        "<!doctype html><title>Ledger</title>", encoding="utf-8"
    )
    return root


def _with_placement(content: bytes) -> bytes:
    """The same canonical archive whose manifest ui still declares a placement."""

    return _rewrite_manifest(content, _declare_placement)


def _declare_placement(manifest: dict) -> None:
    manifest["extensions"]["dev.perdura"]["ui"]["mount_point"] = "whole_page"


def _rewrite_manifest(content: bytes, change: Callable[[dict], None]) -> bytes:
    output = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(content)) as source,
        zipfile.ZipFile(output, mode="w") as archive,
    ):
        for info in source.infolist():
            data = source.read(info)
            if info.filename == "plugin.json":
                manifest = json.loads(data)
                change(manifest)
                data = json.dumps(manifest, sort_keys=True).encode("utf-8")
            archive.writestr(info, data)
    return output.getvalue()


@pytest.mark.parametrize("declare_ui", [True, False, "own-page"])
def test_upload_refuses_executable_workspace_app_before_module_import(
    tmp_path: Path, declare_ui: bool | str
) -> None:
    if declare_ui == "own-page":
        root = _write_own_page(tmp_path / _NAME, _NAME)
        (root / "dev.perdura").mkdir()
        path = root / "plugin.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["extensions"]["dev.perdura"]["entrypoint"] = (
            "dev.perdura/plugin.py:register"
        )
        path.write_text(json.dumps(manifest), encoding="utf-8")
    else:
        root = _write_source(tmp_path / "ledger")
    marker = tmp_path / "host-import"
    (root / "dev.perdura" / "plugin.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
        "def register(ctx):\n    raise RuntimeError('unexpected registration')\n",
        encoding="utf-8",
    )
    if not declare_ui:
        manifest_path = root / "plugin.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        del manifest["extensions"]["dev.perdura"]["ui"]
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    content = build_canonical_plugin_package(root).content

    with open_test_http_sync_client(
        create_test_http_app(tmp_path / "instance")
    ) as client:
        response = _upload(client, content, "refuse-executable-app")
        assert response.status_code == 400, response.text
        problem = response.json()["detail"]
        assert problem["code"] == "validation"
        assert problem["detail"]["rules"] == ["PLG-APP-PROFILE"]
        assert not _catalog_has(client, _NAME)
        assert not marker.exists()


@pytest.mark.anyio
@pytest.mark.parametrize("declare_ui", [True, False])
async def test_retained_executable_app_cannot_activate_or_reenable(
    tmp_path: Path,
    declare_ui: bool,
) -> None:
    root = _write_source(tmp_path / "legacy-app")
    if not declare_ui:
        manifest_path = root / "plugin.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        del manifest["extensions"]["dev.perdura"]["ui"]
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        shutil.rmtree(root / "dashboard")
    marker = tmp_path / "legacy-module-import"
    (root / "dev.perdura" / "plugin.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
        "def register(ctx):\n    raise RuntimeError('unexpected registration')\n",
        encoding="utf-8",
    )
    package = build_canonical_plugin_package(root)
    instance = tmp_path / "instance"
    app = create_test_http_app(instance)
    async with serve_http_app(app) as base_url, app.router.lifespan_context(app):
        async with served_app_client(base_url, token=http_app_token(app)) as client:
            created = await client.post(
                "/ui-api/v1/contexts",
                json={"name": "Legacy App"},
                headers={"Idempotency-Key": "legacy-workspace"},
            )
            assert created.is_success, created.text
            workspace = ContextId(created.json()["context_id"])
            runtime = host_server_state(app).services.runtime
            # Record the immutable package as an earlier Host would have done.
            resource = runtime.instance_resource_service().prepare(
                idempotency_key=IdempotencyKey("legacy-app-resource"),
                data=package.content,
                media_type=MediaType("application/zip"),
            )
            command_id = CommandId("admit-legacy-app")
            await runtime.submit_instance(
                Command(
                    command_id=command_id,
                    name=ADMIT_INSTANCE_PLUGIN,
                    data=AdmitInstancePlugin(
                        name=package.manifest.name,
                        version=package.manifest.version,
                        content_digest=package.content_digest,
                        package=resource,
                        manifest=package.manifest,
                        message_id=derive_message_id(command_id, 1),
                        resource_message_id=derive_message_id(command_id, 0),
                        occurred_at=runtime.command_time(),
                        admitted_for=workspace,
                    ),
                )
            )
            plugins = f"/ui-api/v1/contexts/{workspace}/plugins"
            current = await client.get(plugins)
            disabled = await client.patch(
                f"{plugins}/{_NAME}/binding",
                headers={"Idempotency-Key": "disable-legacy-app"},
                json={
                    "decision": "disable",
                    "expected_revision": current.json()["revision"],
                },
            )
            assert disabled.is_success, disabled.text
            rebound = await client.patch(
                f"{plugins}/{_NAME}/binding",
                headers={"Idempotency-Key": "rebind-legacy-app"},
                json={
                    "decision": "bind",
                    "version": _VERSION,
                    "expected_revision": disabled.json()["revision"],
                },
            )
            assert rebound.is_client_error, rebound.text
            assert rebound.json()["detail"]["detail"]["rules"] == ["PLG-APP-PROFILE"]
            assert not marker.exists()
            activated = await client.post(
                f"/ui-api/v1/plugins/{_NAME}/{_VERSION}/activate",
                headers={"Idempotency-Key": "activate-legacy-app"},
            )
            assert activated.is_client_error, activated.text
            assert activated.json()["detail"]["detail"]["rules"] == ["PLG-APP-PROFILE"]
            assert not marker.exists()

    reopened = create_test_http_app(instance)
    async with reopened.router.lifespan_context(reopened):
        assert not marker.exists()


def _upload(client: TestClient, content: bytes, key: str):
    return client.post(
        "/ui-api/v1/plugins/package",
        files={"file": ("package.zip", content, "application/zip")},
        headers={"Idempotency-Key": key},
    )


def _catalog_has(client: TestClient, name: str) -> bool:
    catalog = client.get("/ui-api/v1/plugins/catalog")
    assert catalog.status_code == 200, catalog.text
    return name in {item["name"] for item in catalog.json()["packages"]}


def test_an_installed_plugin_ui_is_its_workspace_s_app_and_a_placement_is_refused(
    tmp_path: Path,
) -> None:
    root = _write_source(tmp_path / "ledger")
    manifest_path = root / "plugin.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    del manifest["extensions"]["dev.perdura"]["entrypoint"]
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    shutil.rmtree(root / "dev.perdura")
    content = build_canonical_plugin_package(root).content

    with open_test_http_sync_client(create_test_http_app(tmp_path / "instance")) as (
        client
    ):
        refused = _upload(client, _with_placement(content), "admit-placed-ledger")
        assert refused.status_code == 400, refused.text
        assert refused.json()["detail"]["code"] == "validation"
        assert not _catalog_has(client, _NAME)

        admitted = _upload(client, content, "admit-ledger")
        assert admitted.status_code == 200, admitted.text
        created = client.post(
            "/ui-api/v1/contexts",
            json={"name": "Household"},
            headers={"Idempotency-Key": "create-household"},
        )
        assert created.status_code == 200, created.text
        workspace = created.json()["context_id"]
        plugins = client.get(f"/ui-api/v1/contexts/{workspace}/plugins")
        assert plugins.status_code == 200, plugins.text
        bound = client.patch(
            f"/ui-api/v1/contexts/{workspace}/plugins/{_NAME}/binding",
            json={
                "expected_revision": plugins.json()["revision"],
                "decision": "bind",
                "version": _VERSION,
            },
            headers={"Idempotency-Key": "bind-ledger"},
        )
        assert bound.status_code == 200, bound.text

        applications = client.get(f"/ui-api/v1/contexts/{workspace}/applications")
        assert applications.status_code == 200, applications.text
        assert [
            (item["plugin_name"], item["plugin_version"], item["unavailable_reason"])
            for item in applications.json()["items"]
        ] == [(_NAME, _VERSION, None)]


def test_the_scaffolded_app_manifest_passes_plugin_validation(tmp_path: Path) -> None:
    scaffold = render_plugin_scaffold(
        PluginScaffoldRequest(
            name=PluginName("ledger"),
            version=PluginVersion("1.0.0"),
            capabilities=(PluginScaffoldCapability.DASHBOARD,),
        )
    )
    root = _write_scaffold(tmp_path / "ledger", scaffold)

    errors = [
        violation
        for violation in validate_plugin(ValidationTarget(plugin_dir=root))
        if violation.severity is RuleSeverity.ERROR
    ]

    assert errors == []


def _write_scaffold(root: Path, scaffold: PluginScaffold) -> Path:
    for file in scaffold.files:
        target = root / file.relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(file.content, encoding="utf-8")
    return root


def _write_own_page(root: Path, name: str, *, hostile: bool = False) -> Path:
    scaffold = render_plugin_scaffold(
        PluginScaffoldRequest(
            name=PluginName(name),
            version=PluginVersion(_VERSION),
            template=PluginAppTemplate.OWN_PAGE,
        )
    )
    _write_scaffold(root, scaffold)
    if hostile:
        dashboard = root / "dashboard"
        (dashboard / "app.js").unlink()
        (dashboard / "style.css").unlink()
        fixtures = Path("apps/dashboard-web/tests/integration/fixtures/hostile-app")
        for file in fixtures.iterdir():
            shutil.copyfile(file, dashboard / file.name)
        (dashboard / "pixel.png").write_bytes(
            b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
                "/x8AAwMCAO+X2WQAAAAASUVORK5CYII="
            )
        )
        path = root / "plugin.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["extensions"]["dev.perdura"]["ui"]["command_app"]["page_files"] = [
            f"dashboard/{file.name}" for file in sorted(dashboard.iterdir())
        ]
        path.write_text(json.dumps(manifest), encoding="utf-8")
    return root


@pytest.mark.parametrize("problem", ["missing", "extra", "count", "file", "total"])
def test_own_page_admission_requires_bounded_declared_files(
    tmp_path: Path, problem: str
) -> None:
    root = _write_own_page(tmp_path / _NAME, _NAME)
    if problem == "missing":
        (root / "dashboard/app.js").unlink()
    elif problem == "extra":
        (root / "dashboard/undeclared.js").touch()
    elif problem == "file":
        (root / "dashboard/style.css").write_bytes(b" " * (APP_PAGE_MAX_FILE_BYTES + 1))
    elif problem == "total":
        path = root / "plugin.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        files = manifest["extensions"]["dev.perdura"]["ui"]["command_app"]["page_files"]
        for index in range(APP_PAGE_MAX_TOTAL_BYTES // APP_PAGE_MAX_FILE_BYTES + 1):
            relative = f"dashboard/large-{index}.css"
            files.append(relative)
            (root / relative).write_bytes(b" " * APP_PAGE_MAX_FILE_BYTES)
        path.write_text(json.dumps(manifest), encoding="utf-8")
    content = build_canonical_plugin_package(root).content
    if problem == "count":

        def add_files(manifest: dict) -> None:
            view = manifest["extensions"]["dev.perdura"]["ui"]["command_app"]
            view["page_files"].extend(
                f"dashboard/extra-{index}.css" for index in range(APP_PAGE_MAX_FILES)
            )

        content = _rewrite_manifest(content, add_files)
    with open_test_http_sync_client(
        create_test_http_app(tmp_path / "instance")
    ) as client:
        response = _upload(client, content, f"own-page-{problem}")
        assert response.status_code == 400, response.text
        assert not _catalog_has(client, _NAME)


async def _install_app(
    client: httpx.AsyncClient, context: ContextId, name: str, root: Path
) -> tuple[dict, PluginContentDigest]:
    package = build_canonical_plugin_package(root)
    upload = await client.post(
        "/ui-api/v1/plugins/package",
        files={"file": ("app.zip", package.content, "application/zip")},
        headers={"Idempotency-Key": f"admit-{name}"},
    )
    assert upload.is_success, upload.text
    plugins = f"/ui-api/v1/contexts/{context}/plugins"
    current = await client.get(plugins)
    bound = await client.patch(
        f"{plugins}/{name}/binding",
        json={
            "expected_revision": current.json()["revision"],
            "decision": "bind",
            "version": _VERSION,
        },
        headers={"Idempotency-Key": f"bind-{name}"},
    )
    assert bound.is_success, bound.text
    apps = await client.get(f"/ui-api/v1/contexts/{context}/applications")
    assert apps.is_success, apps.text
    (application,) = (
        item for item in apps.json()["items"] if item["plugin_name"] == name
    )
    if application["bridge"].get("own_page"):
        assert (await client.get(application["src"])).status_code == 404
        assert (
            await client.get(
                application["src"].replace("index.html", "app.js"),
                headers={"Sec-Fetch-Dest": "iframe"},
            )
        ).status_code == 404
    return application, package.content_digest


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Observe the real Dashboard App frame using prepared headless Chromium on a scratch Host.",
)
async def _verify_own_page_browser(base_url: str, token: str, fixture: Path) -> None:
    result = await anyio.run_process(
        [
            node_executable(),
            "apps/dashboard-web/tests/integration/ownPageFlow.mjs",
            base_url,
            str(fixture),
        ],
        env={**subprocess_environment(), "PERDURA_TEST_API_TOKEN": token},
        check=False,
    )
    assert result.returncode == 0, result.stderr.decode()


@pytest.mark.anyio
@pytest.mark.skipif(
    shutil.which("sandbox-exec") is None,
    reason="This acceptance case exercises the native macOS shell boundary",
)
async def test_own_page_browser_confinement_and_native_invocations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance = tmp_path / "instance"
    list_page = _write_own_page(tmp_path / "own-list", "own-list")
    hostile_page = _write_own_page(
        tmp_path / "hostile-app", "hostile-app", hostile=True
    )
    bare_page = _write_own_page(tmp_path / "bare-page", "bare-page")
    (bare_page / "dashboard/index.html").write_text(
        "<!doctype html><h1>Reading list</h1><ul><li>Example</li></ul>",
        encoding="utf-8",
    )
    trusted_list = _write_scaffold(
        tmp_path / "trusted-list",
        render_plugin_scaffold(
            PluginScaffoldRequest(
                name=PluginName("trusted-list"),
                version=PluginVersion(_VERSION),
                template=PluginAppTemplate.LIST,
            )
        ),
    )
    async with scripted_inference(
        instance, monkeypatch, ("Setup verification succeeded.",)
    ) as inference:
        app = create_test_http_app(instance)
        async with serve_http_app(app) as base_url, app.router.lifespan_context(app):
            token = http_app_token(app)
            async with served_app_client(base_url, token=token) as client:
                config = await client.get("/ui-api/v1/setup/config")
                applied = await client.post(
                    "/ui-api/v1/setup/config",
                    json={"models": config.json()["models"]},
                    headers={"Idempotency-Key": "own-page-setup-config"},
                )
                assert applied.is_success, applied.text
                setup = await client.post(
                    "/ui-api/v1/setup/complete",
                    headers={"Idempotency-Key": "own-page-setup"},
                )
                assert setup.is_success and setup.json()["completed"], setup.text
                created = await client.post(
                    "/ui-api/v1/contexts",
                    json={"name": "Own page"},
                    headers={"Idempotency-Key": "own-page-context"},
                )
                assert created.is_success, created.text
                context = ContextId(created.json()["context_id"])
                listing, digest = await _install_app(
                    client, context, "own-list", list_page
                )
                hostile, hostile_digest = await _install_app(
                    client, context, "hostile-app", hostile_page
                )
                bare, _ = await _install_app(client, context, "bare-page", bare_page)
                trusted, _ = await _install_app(
                    client, context, "trusted-list", trusted_list
                )
                data = context_app_data_dir(instance, context, PluginName("own-list"))
                data.mkdir(parents=True, exist_ok=True)
                hostile_data = context_app_data_dir(
                    instance, context, PluginName("hostile-app")
                )
                hostile_data.mkdir(parents=True, exist_ok=True)
                (hostile_data / "state.json").write_text(
                    json.dumps(
                        {
                            "revision": 0,
                            "data": {
                                "items": ["http://example.test/own-page-rendered-link"]
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                fixture = tmp_path / "own-page-frames.json"
                fixture.write_text(
                    json.dumps(
                        {
                            "list": listing,
                            "trustedList": trusted,
                            "bare": bare,
                            "hostile": hostile,
                            "statePath": str(data / "state.json"),
                        }
                    ),
                    encoding="utf-8",
                )
                model_calls = inference.request_count
                await _verify_own_page_browser(base_url, token, fixture)
                state = await host_server_state(app).services.runtime.snapshot(context)
                assert not state.runs and not state.steps
                assert inference.request_count == model_calls
                invocations = [
                    operation
                    for operation in state.operations.operations
                    if operation.request.name == "shell.invocation"
                ]
                call_ids = set()
                ports = []
                digests = {
                    "own-list.status": digest,
                    "hostile-app.status": hostile_digest,
                }
                for operation in invocations:
                    origin = operation.origin
                    assert isinstance(origin, AppPortOperationOrigin)
                    assert operation.run_id is None
                    assert operation.outcome is OperationOutcome.SUCCEEDED
                    assert origin.context_id == origin.declaring_context_id == context
                    assert origin.content_digest == digests[origin.port_name]
                    ports.append(origin.port_name)
                    call_ids.add(origin.call_id)
                assert sorted(ports) == [
                    "hostile-app.status",
                    *(["own-list.status"] * 5),
                ]
                assert len(call_ids) == 6


@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="Render the installed template assets against the ephemeral loopback Host with prepared headless Playwright.",
)
async def _verify_template_frames(
    base_url: str, manifest: Path, captures: str | None
) -> None:
    completed = await anyio.run_process(
        [
            node_executable(),
            "apps/dashboard-web/tests/integration/pluginTemplatesFlow.mjs",
            base_url,
            str(manifest),
            *([captures] if captures else []),
        ],
        env=subprocess_environment(),
        check=False,
    )
    assert completed.returncode == 0, completed.stderr.decode("utf-8")


@pytest.mark.anyio
async def test_all_app_templates_pack_enable_and_render(tmp_path: Path) -> None:
    instance = tmp_path / "instance"
    runner = StarterCommandRunner(instance)
    app = create_test_http_app(instance, app_shell_invocation=runner)
    async with serve_http_app(app) as base_url, app.router.lifespan_context(app):
        async with served_app_client(base_url, token=http_app_token(app)) as client:
            created = await client.post(
                "/ui-api/v1/contexts",
                json={"name": "App templates"},
                headers={"Idempotency-Key": "create-template-workspace"},
            )
            assert created.is_success, created.text
            workspace = created.json()["context_id"]
            plugins_url = f"/ui-api/v1/contexts/{workspace}/plugins"
            widgets = tuple(
                template
                for template in PluginAppTemplate
                if template is not PluginAppTemplate.OWN_PAGE
            )
            for template in widgets:
                for width in (1440, 390):
                    name = f"starter-{template}-{width}"
                    scaffold = render_plugin_scaffold(
                        PluginScaffoldRequest(
                            name=PluginName(name),
                            version=PluginVersion(_VERSION),
                            template=template,
                        )
                    )
                    root = _write_scaffold(tmp_path / name, scaffold)
                    package = build_canonical_plugin_package(root)
                    runner.scripts[package.content_digest] = root / "commands/state.py"
                    admitted = await client.post(
                        "/ui-api/v1/plugins/package",
                        files={
                            "file": ("package.zip", package.content, "application/zip")
                        },
                        headers={"Idempotency-Key": f"admit-{name}"},
                    )
                    assert admitted.is_success, admitted.text
                    plugins = await client.get(plugins_url)
                    assert plugins.is_success, plugins.text
                    bound = await client.patch(
                        f"{plugins_url}/{name}/binding",
                        json={
                            "expected_revision": plugins.json()["revision"],
                            "decision": "bind",
                            "version": _VERSION,
                        },
                        headers={"Idempotency-Key": f"bind-{name}"},
                    )
                    assert bound.is_success, bound.text

            apps = await client.get(f"/ui-api/v1/contexts/{workspace}/applications")
            assert apps.is_success, apps.text
            items = {item["plugin_name"]: item for item in apps.json()["items"]}
            assert set(items) == {
                f"starter-{template}-{width}"
                for template in widgets
                for width in (1440, 390)
            }
            assert all(item["unavailable_reason"] is None for item in items.values())
            manifest = tmp_path / "template-frames.json"
            manifest.write_text(
                json.dumps(
                    {
                        template: {
                            width: items[f"starter-{template}-{width}"]
                            for width in (1440, 390)
                        }
                        for template in widgets
                    }
                ),
                encoding="utf-8",
            )
            await _verify_template_frames(
                base_url,
                manifest,
                os.environ.get("PERDURA_TEMPLATE_CAPTURES"),
            )


def _bind_app(
    client: TestClient, context: str, decision: str, version: str | None
) -> None:
    url = f"/ui-api/v1/contexts/{context}/plugins"
    plugins = client.get(url)
    assert plugins.is_success, plugins.text
    response = client.patch(
        f"{url}/{_NAME}/binding",
        json={
            "expected_revision": plugins.json()["revision"],
            "decision": decision,
            "version": version,
        },
        headers={
            "Idempotency-Key": f"{decision}-{version}-{plugins.json()['revision']}"
        },
    )
    assert response.is_success, response.text


def _app_view(client: TestClient, context: str) -> dict:
    response = client.get(f"/ui-api/v1/contexts/{context}/applications")
    assert response.is_success, response.text
    return next(
        item for item in response.json()["items"] if item["plugin_name"] == _NAME
    )


def _app_port_url(client: TestClient, context: str, action: str = "status") -> str:
    bridge = _app_view(client, context)["bridge"]
    port = f"{_NAME}.{action}"
    assert port in bridge["ports"]
    return f"/bridge/v1/plugin-ports/{bridge['token']}/{port}"


def _read_app(client: TestClient, port: str) -> dict:
    response = client.post(port, json={})
    assert response.is_success, response.text
    return response.json()


@pytest.mark.parametrize("template", list(PluginAppTemplate))
def test_app_data_survives_package_and_host_lifecycles(
    tmp_path: Path, template: PluginAppTemplate
) -> None:
    instance = tmp_path / "instance"
    runner = StarterCommandRunner(instance)

    def package(version: str) -> bytes:
        scaffold = render_plugin_scaffold(
            PluginScaffoldRequest(
                name=PluginName(_NAME),
                version=PluginVersion(version),
                template=template,
            )
        )
        source = _write_scaffold(tmp_path / version, scaffold)
        built = build_canonical_plugin_package(source)
        runner.scripts[built.content_digest] = source / "commands/state.py"
        return built.content

    def workspace(client: TestClient, name: str) -> str:
        result = client.post(
            "/ui-api/v1/contexts",
            json={"name": name},
            headers={"Idempotency-Key": name},
        )
        assert result.is_success, result.text
        return result.json()["context_id"]

    newer = "1.1.0"
    first_package, second_package = package(_VERSION), package(newer)
    with open_test_http_sync_client(
        create_test_http_app(instance, app_shell_invocation=runner)
    ) as client:
        personal_response = client.get("/ui-api/v1/personal-context")
        assert personal_response.is_success, personal_response.text
        personal = personal_response.json()["context_id"]
        first = workspace(client, "Household")
        second = workspace(client, "School")
        admitted = _upload(client, first_package, "first-version")
        assert admitted.is_success, admitted.text
        _bind_app(client, personal, "bind", _VERSION)

        first_port = _app_port_url(client, first)
        sample = _read_app(client, first_port)
        if template is PluginAppTemplate.LIST:
            assert sample["updated_at"] is None
            saved = client.post(_app_port_url(client, first, "refresh"), json={})
            assert saved.is_success, saved.text
            expected = saved.json()
            assert expected["updated_at"]
            assert expected["items"] == sample["items"]
        else:
            expected = {
                "revision": sample["revision"] + 1,
                "data": {"value": "household"},
            }
            saved = client.post(
                first_port, json={"save": {**sample, "data": expected["data"]}}
            )
            assert saved.is_success, saved.text
            assert saved.json() == expected
            stale = client.post(first_port, json={"save": sample})
            assert stale.is_client_error, stale.text
        stored = client.get(
            f"/ui-api/v1/contexts/{first}/files/content",
            params={"root": "agent", "path": f"apps/{_NAME}/state.json"},
        )
        assert stored.is_success, stored.text
        assert stored.json() == expected

        assert _read_app(client, first_port) == expected
        assert _read_app(client, _app_port_url(client, second)) == sample
        assert _read_app(client, _app_port_url(client, personal)) == sample

        admitted = _upload(client, second_package, "upgrade")
        assert admitted.is_success, admitted.text
        _bind_app(client, personal, "bind", newer)
        assert _read_app(client, _app_port_url(client, first)) == expected

    with open_test_http_sync_client(
        create_test_http_app(instance, app_shell_invocation=runner)
    ) as client:
        assert _read_app(client, _app_port_url(client, first)) == expected
        personal_app = _app_view(client, personal)
        page = client.get(personal_app["src"], headers={"Sec-Fetch-Dest": "iframe"})
        assert page.is_success, page.text
        assert _read_app(client, _app_port_url(client, personal)) == sample
        _bind_app(client, personal, "release", None)
        for version in (_VERSION, newer):
            removal = client.delete(
                f"/ui-api/v1/plugins/{_NAME}/{version}",
                headers={"Idempotency-Key": f"remove-{version}"},
            )
            assert removal.is_success, removal.text
            assert removal.json()["refusal"] is None, removal.text
        assert not _catalog_has(client, _NAME)

        admitted = _upload(client, second_package, "reinstall")
        assert admitted.is_success, admitted.text
        _bind_app(client, personal, "bind", newer)
        assert _read_app(client, _app_port_url(client, first)) == expected
        assert _read_app(client, _app_port_url(client, second)) == sample


class RefusingCommandRunner:
    def __init__(self) -> None:
        self.calls: list[AppShellInvocation] = []
        self.entered = anyio.Event()
        self.release = anyio.Event()
        self.output: AppShellOutput | None = None

    async def run_one_invocation(
        self, invocation: AppShellInvocation
    ) -> Result[AppShellOutput, AppPortProblem]:
        self.calls.append(invocation)
        self.entered.set()
        await self.release.wait()
        if self.output is not None:
            return Success(self.output)
        return Failure(
            AppPortProblem(
                code=AppPortProblemCode.PERMISSION_REFUSED,
                message="Network permission is required.",
                detail={"target": "example.test:443"},
            )
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "template", [PluginAppTemplate.TOOL, PluginAppTemplate.OWN_PAGE]
)
async def test_command_bridge_uses_the_exact_port_and_releases_the_app_slot(
    tmp_path: Path,
    template: PluginAppTemplate,
) -> None:
    instance = tmp_path / "instance"
    runner = RefusingCommandRunner()
    scaffold = render_plugin_scaffold(
        PluginScaffoldRequest(
            name=PluginName(_NAME),
            version=PluginVersion(_VERSION),
            template=template,
        )
    )
    package = build_canonical_plugin_package(
        _write_scaffold(tmp_path / "app", scaffold)
    )
    app = create_test_http_app(instance, app_shell_invocation=runner)
    async with serve_http_app(app) as base_url, app.router.lifespan_context(app):
        async with served_app_client(base_url, token=http_app_token(app)) as client:
            workspace = (
                await client.post(
                    "/ui-api/v1/contexts",
                    json={"name": "Command port"},
                    headers={"Idempotency-Key": "create-command-workspace"},
                )
            ).json()["context_id"]
            admitted = await client.post(
                "/ui-api/v1/plugins/package",
                files={"file": ("app.zip", package.content, "application/zip")},
                headers={"Idempotency-Key": "admit-command-app"},
            )
            assert admitted.is_success, admitted.text
            plugins = f"/ui-api/v1/contexts/{workspace}/plugins"
            before_bind = await client.get(plugins)
            bound = await client.patch(
                f"{plugins}/{_NAME}/binding",
                headers={"Idempotency-Key": "bind-command-app"},
                json={
                    "decision": "bind",
                    "version": _VERSION,
                    "expected_revision": before_bind.json()["revision"],
                },
            )
            assert bound.is_success, bound.text
            runtime = host_server_state(app).services.runtime
            before = await runtime.snapshot(ContextId(workspace))
            apps = await client.get(f"/ui-api/v1/contexts/{workspace}/applications")
            (application,) = apps.json()["items"]
            (port,) = application["bridge"]["ports"]
            prefix = f"/bridge/v1/plugin-ports/{application['bridge']['token']}"
            unstated = await client.post(f"{prefix}/unstated", json={})
            assert unstated.status_code == 404
            assert runner.calls == []

            async def refused_call() -> None:
                refused = await client.post(
                    f"{prefix}/{port}", json={"data_dir": "client data"}
                )
                assert refused.status_code == 403, refused.text
                problem = refused.json()["detail"]["detail"]["app_port_problem"]
                assert problem["code"] == "permission_refused"
                assert problem["detail"]["target"] == "example.test:443"

            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                async with anyio.create_task_group() as tasks:
                    tasks.start_soon(refused_call)
                    await runner.entered.wait()
                    busy = await client.post(f"{prefix}/{port}", json={})
                    assert busy.status_code == 409, busy.text
                    assert (
                        busy.json()["detail"]["detail"]["app_port_problem"]["code"]
                        == "command_busy"
                    )
                    runner.release.set()
            (call,) = runner.calls
            assert call.origin.context_id == workspace
            assert call.origin.content_digest == package.content_digest
            assert call.origin.port_name == port
            placed = call.bind_placement(
                data_dir=tmp_path / "app-data",
                script=tmp_path / "app/commands/state.py",
            )
            assert isinstance(placed.input, str)
            assert json.loads(placed.input) == {
                "data_dir": str(tmp_path / "app-data"),
                "request": {"data_dir": "client data"},
            }
            runner.output = AppShellOutput(exit_code=0, stdout=b"[1,2]")
            retried = await client.post(f"{prefix}/{port}", json={})
            assert retried.json() == [1, 2]
            assert runner.calls[1].origin.call_id != call.origin.call_id
            oversized = await client.post(
                f"{prefix}/{port}", json={"value": "x" * APP_REQUEST_BYTES}
            )
            assert oversized.status_code == 400
            assert (
                oversized.json()["detail"]["detail"]["app_port_problem"]["code"]
                == "request_too_large"
            )
            assert len(runner.calls) == 2
            runner.output = AppShellOutput(
                exit_code=0, stdout=b"x" * (APP_OUTPUT_BYTES + 1)
            )
            response = await client.post(f"{prefix}/{port}", json={})
            assert response.status_code == 400
            assert (
                response.json()["detail"]["detail"]["app_port_problem"]["code"]
                == "response_too_large"
            )
            after = await runtime.snapshot(ContextId(workspace))
            assert after.runs == before.runs
            assert after.steps == before.steps


@pytest.mark.anyio
@pytest.mark.skipif(
    shutil.which("sandbox-exec") is None and shutil.which("bwrap") is None,
    reason="This acceptance case exercises the native shell boundary",
)
async def test_an_app_command_records_one_native_invocation_and_keeps_its_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded = record_launch_sources(monkeypatch)
    launch_entered = anyio.Event()
    recovered = anyio.Event()
    catch_up = RecordedOperationRecovery.catch_up
    launch = ContextShellExecutor.launch_one

    async def recover_after_request(
        recovery: RecordedOperationRecovery, context_id: ContextId
    ) -> None:
        state = await recovery.runtime.snapshot(context_id)
        if state.record.layer is not AgentRole.WORKSPACE:
            await catch_up(recovery, context_id)
            return
        await launch_entered.wait()
        try:
            await catch_up(recovery, context_id)
        finally:
            recovered.set()

    async def launch_after_recovery(shell: ContextShellExecutor, *args, **kwargs):
        launch_entered.set()
        await recovered.wait()
        return await launch(shell, *args, **kwargs)

    monkeypatch.setattr(RecordedOperationRecovery, "catch_up", recover_after_request)
    monkeypatch.setattr(ContextShellExecutor, "launch_one", launch_after_recovery)
    instance = tmp_path / "instance"
    source = _write_scaffold(
        tmp_path / "echo",
        render_plugin_scaffold(
            PluginScaffoldRequest(
                name=PluginName(_NAME),
                version=PluginVersion(_VERSION),
                template=PluginAppTemplate.TOOL,
            )
        ),
    )
    (source / "commands/state.py").write_text(
        """import json
import sys
from pathlib import Path

call = json.load(sys.stdin)
request = call["request"]
if request.get("oversize"):
    print(json.dumps("x" * (270 * 1024)))
else:
    data = Path(call["data_dir"]) / "result.json"
    data.write_text(json.dumps(request))
    print(json.dumps({"received": json.loads(data.read_text())}))
""",
        encoding="utf-8",
    )
    package = build_canonical_plugin_package(source)
    async with scripted_inference(instance, monkeypatch, ()) as inference:
        app = create_test_http_app(instance)
        async with serve_http_app(app) as base_url, app.router.lifespan_context(app):
            async with served_app_client(base_url, token=http_app_token(app)) as client:
                created = await client.post(
                    "/ui-api/v1/contexts",
                    json={"name": "App command"},
                    headers={"Idempotency-Key": "app-command-context"},
                )
                assert created.is_success, created.text
                context = ContextId(created.json()["context_id"])
                admitted = await client.post(
                    "/ui-api/v1/plugins/package",
                    files={"file": ("app.zip", package.content, "application/zip")},
                    headers={"Idempotency-Key": "app-command-admission"},
                )
                assert admitted.is_success, admitted.text
                plugins = f"/ui-api/v1/contexts/{context}/plugins"
                current = await client.get(plugins)
                bound = await client.patch(
                    f"{plugins}/{_NAME}/binding",
                    json={
                        "expected_revision": current.json()["revision"],
                        "decision": "bind",
                        "version": _VERSION,
                    },
                    headers={"Idempotency-Key": "app-command-binding"},
                )
                assert bound.is_success, bound.text
                apps = await client.get(f"/ui-api/v1/contexts/{context}/applications")
                (application,) = apps.json()["items"]
                bridge = application["bridge"]
                (port,) = bridge["ports"]
                url = f"/bridge/v1/plugin-ports/{bridge['token']}/{port}"
                request = {"message": "stdin", "nested": [42, None]}

                echoed = await client.post(url, json=request)
                assert echoed.is_success, echoed.text
                assert echoed.json() == {"received": request}

                stop = PersistentShell.stop

                async def stop_without_acknowledging(shell: PersistentShell) -> None:
                    await stop(shell)
                    raise OSError("receiver teardown acknowledgement lost")

                with monkeypatch.context() as teardown:
                    teardown.setattr(
                        PersistentShell, "stop", stop_without_acknowledging
                    )
                    second = await client.post(url, json={"after": "teardown"})
                    assert second.is_success, second.text
                    assert second.json() == {"received": {"after": "teardown"}}

                oversized = await client.post(url, json={"oversize": True})
                assert oversized.status_code == 400, oversized.text
                assert (
                    oversized.json()["detail"]["detail"]["app_port_problem"]["code"]
                    == "response_too_large"
                )

                runtime = host_server_state(app).services.runtime
                state = await runtime.snapshot(context)
                assert (
                    len(state.runs) == len(state.steps) == inference.request_count == 0
                )
                invocations = [
                    operation
                    for operation in state.operations.operations
                    if operation.request.name == "shell.invocation"
                ]
                assert len(invocations) == 3
                origins = []
                for operation in invocations:
                    origin = operation.origin
                    assert isinstance(origin, AppPortOperationOrigin)
                    assert operation.run_id is None
                    assert operation.outcome is OperationOutcome.SUCCEEDED
                    assert origin.context_id == origin.declaring_context_id == context
                    assert origin.content_digest == package.content_digest
                    assert origin.port_name == port
                    origins.append(origin.call_id)
                assert len(set(origins)) == 3
                # No code ran here, so nothing provisioned a Python environment.
                assert recorded.launches
                recorded.require_every_source()


@pytest.mark.anyio
@pytest.mark.skipif(
    shutil.which("sandbox-exec") is None,
    reason="This acceptance case exercises the native macOS shell boundary",
)
async def test_a_list_button_records_one_workspace_invocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance = tmp_path / "instance"
    scaffold = render_plugin_scaffold(
        PluginScaffoldRequest(
            name=PluginName(_NAME),
            version=PluginVersion(_VERSION),
            template=PluginAppTemplate.LIST,
        )
    )
    package = build_canonical_plugin_package(
        _write_scaffold(tmp_path / "list", scaffold)
    )
    async with scripted_inference(instance, monkeypatch, ()) as inference:
        app = create_test_http_app(instance)
        async with serve_http_app(app) as base_url, app.router.lifespan_context(app):
            async with served_app_client(base_url, token=http_app_token(app)) as client:
                created = await client.post(
                    "/ui-api/v1/contexts",
                    json={"name": "List command"},
                    headers={"Idempotency-Key": "list-command-context"},
                )
                assert created.is_success, created.text
                context = ContextId(created.json()["context_id"])
                uploaded = await client.post(
                    "/ui-api/v1/plugins/package",
                    files={"file": ("list.zip", package.content, "application/zip")},
                    headers={"Idempotency-Key": "list-admission"},
                )
                assert uploaded.is_success, uploaded.text
                plugins = f"/ui-api/v1/contexts/{context}/plugins"
                before_bind = await client.get(plugins)
                bound = await client.patch(
                    f"{plugins}/{_NAME}/binding",
                    json={
                        "expected_revision": before_bind.json()["revision"],
                        "decision": "bind",
                        "version": _VERSION,
                    },
                    headers={"Idempotency-Key": "list-binding"},
                )
                assert bound.is_success, bound.text
                apps = await client.get(f"/ui-api/v1/contexts/{context}/applications")
                assert apps.is_success, apps.text
                (application,) = apps.json()["items"]
                fixture = tmp_path / "list-frame.json"
                fixture.write_text(
                    json.dumps({"list": {"1440": {**application, "native": True}}}),
                    encoding="utf-8",
                )
                await _verify_template_frames(base_url, fixture, None)

                runtime = host_server_state(app).services.runtime
                state = await runtime.snapshot(context)
                assert (
                    len(state.runs) == len(state.steps) == inference.request_count == 0
                )
                invocations = [
                    operation
                    for operation in state.operations.operations
                    if operation.request.name == "shell.invocation"
                ]
                assert len(invocations) == 2
                for operation, action in zip(
                    invocations, ("status", "refresh"), strict=True
                ):
                    origin = operation.origin
                    assert isinstance(origin, AppPortOperationOrigin)
                    assert operation.run_id is None
                    assert operation.outcome is OperationOutcome.SUCCEEDED
                    assert origin.context_id == origin.declaring_context_id == context
                    assert origin.content_digest == package.content_digest
                    assert origin.port_name == f"{_NAME}.{action}"

                retained = (
                    context_app_data_dir(instance, context, PluginName(_NAME))
                    / "state.json"
                )
                data = json.loads(retained.read_text(encoding="utf-8"))
                assert data["updated_at"] and len(data["items"]) == 2
                retained.write_text("{", encoding="utf-8")
                token = application["bridge"]["token"]
                failed = await client.post(
                    f"/bridge/v1/plugin-ports/{token}/{_NAME}.refresh", json={}
                )
                assert failed.is_client_error, failed.text
                problem = failed.json()["detail"]["detail"]["app_port_problem"]
                assert problem["code"] == "command_failed"
