"""Executable Agent programs for catalog, Skill and Context callables."""

from __future__ import annotations

import json
import os
import shutil
from contextlib import asynccontextmanager
from functools import partial
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit
from zipfile import ZipFile

import httpx
import pytest
from helpers.codex_marketplace import _codex_repository, codex_marketplace_transport
from helpers.context_completion import RunOutcome, wait_for_context_completion
from helpers.conversation_runs import converse, personal_context_id
from helpers.host_context_observation import PARK_PROGRAM, wait_for_context_state
from helpers.host_context_observation import parked as _parked
from helpers.host_state import host_server_state
from helpers.http_app import (
    create_test_http_app,
    http_app_token,
    read_test_context_steps,
    read_test_contextdir_file,
)
from helpers.http_sdk_lane_app import open_lane_host
from helpers.json_narrowing import as_dict, as_list
from helpers.queued_inference import (
    execute_python_turn,
    scripted_inference,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    allow_instance_leavings,
    create_agent_context,
    execute_agent_program,
    json_field,
    json_object,
    observed_once,
    read_written_json_object,
    tool_call_outcomes,
)
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.sandbox_policy import EscalationKind
from perdura.abi.json import JsonObject
from perdura.abi.plugin.external import PluginExternalSource
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    ObjectPermissionRuleDraft,
    PermissionRuleLifetime,
    PermissionRulesDraft,
    PluginBindingPermissionObject,
    PluginCatalogPermissionObject,
)
from perdura.infra.plugin.external_catalog.github_marketplace_source import (
    open_github_marketplace_source,
)
from perdura.infra.plugin.external_catalog.installed_cli_source import (
    InstalledCliCatalogSource,
)
from perdura.infra.process.host_cli import HostCliExecutableUnavailable
from perdura.infra.runtime.sandbox.held_filesystem_view import HostFilesystemResources
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ChannelId,
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    FilesystemPermissionObject,
    IdempotencyKey,
    MessageRequest,
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    PermissionLevel,
    ServicePermissionObject,
)
from perdura.sdk import (
    ContextId as SdkContextId,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)


def _catalog_permissions() -> PermissionRulesDraft:
    return PermissionRulesDraft(
        rules=(
            ObjectPermissionRuleDraft(
                object=PluginCatalogPermissionObject(
                    instance_id=str(LOCAL_INSTANCE_ID), catalog_identity="plugins"
                ),
                level=PermissionLevel.READ_WRITE,
                lifetime=PermissionRuleLifetime.CONTINUING,
            ),
        )
    )


async def _grant_bindings(operator, created, *, names, extra=(), also_allow=()):
    await _grant_context_bindings(
        operator,
        str(created.context_id),
        names=names,
        extra=extra,
        also_allow=also_allow,
    )


async def _grant_context_bindings(
    operator, context_id, *, names, extra=(), also_allow=()
):
    rules = (
        *_catalog_permissions().rules,
        *(
            ObjectPermissionRuleDraft(
                object=PluginBindingPermissionObject(
                    instance_id=str(LOCAL_INSTANCE_ID),
                    context_id=context_id,
                    package_name=name,
                ),
                level=PermissionLevel.READ_WRITE,
                lifetime=PermissionRuleLifetime.CONTINUING,
            )
            for name in names
        ),
        *extra,
    )
    path = f"/ui-api/v1/contexts/{context_id}/permissions"
    current = await operator.get(path)
    assert current.status_code == 200, current.text
    patched = await operator.patch(
        path,
        headers={"Idempotency-Key": "grant-catalog-and-exact-bindings"},
        json={
            "expected_revision": current.json()["revision"],
            "permissions": PermissionRulesDraft(rules=rules).model_dump(mode="json"),
        },
    )
    assert patched.status_code == 200, patched.text
    # The binding rule stays stored. Installing or enabling the package is a
    # sandbox leaving, so always-allow of that package admits it.
    leavings = [("plugin-change", name) for name in names]
    leavings.extend(also_allow)
    await allow_instance_leavings(
        operator,
        leavings,
        idempotency_key="always-allow-plugin-change:" + ",".join(names),
    )


async def _grant_bindings_for_app(app, created, *, names):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://perdura.test",
        headers={"Authorization": f"Bearer {http_app_token(app)}"},
    ) as operator:
        await _grant_bindings(operator, created, names=names)


# The agent program calls workspace.plugins.search(source="codex").
_REMOTE_SEARCH_SOURCE = PluginExternalSource.CODEX


def _cli_executable_name(source: PluginExternalSource) -> str:
    """The executable name the installed-CLI adapter resolves for one source."""

    if source is PluginExternalSource.CLAUDE_CODE:
        return "claude"
    if source is PluginExternalSource.CODEX:
        return "codex"
    raise AssertionError(source)


def _configured_cli_endpoint(executor, executable_name: str) -> str:
    """The service endpoint this executor will demand for one CLI name."""

    try:
        return executor.resolve(executable_name)
    except HostCliExecutableUnavailable:
        return f"host-cli:{executable_name}"


def _scenario_cli_executor(executors, *, executable_name: str):
    """Return the executor the agent catalog probes, and its CLI endpoint.

    Settings-command composition constructs another ``HostCliExecutor`` before
    the resident Host starts. That one records no executable directories and
    refuses task processes. The resident Host records the directories it
    guarantees at startup. Construction order is not that distinction, and the
    two executors are not interchangeable: each endpoint is whatever that
    executor's own snapshot resolves.
    """

    classified = []
    for executor in executors:
        classified.append(
            (
                executor,
                _configured_cli_endpoint(executor, executable_name),
                tuple(executor.host_environment.executable_directories),
            )
        )
    resident = [item for item in classified if item[2]]
    if len(resident) != 1:
        observed = tuple(
            (type(executor).__name__, endpoint, directories)
            for executor, endpoint, directories in classified
        )
        raise AssertionError(
            "remote plugin search uses the one Host CLI executor with "
            f"configured executable directories; observed={observed!r}"
        )
    executor, endpoint, _directories = resident[0]
    return executor, endpoint


async def _grant_remote_sources(operator, created, *, executors):
    executable_name = _cli_executable_name(_REMOTE_SEARCH_SOURCE)
    executor, cli_endpoint = _scenario_cli_executor(
        executors, executable_name=executable_name
    )
    context_id = ContextId(str(created.context_id))
    repository = _codex_repository()
    source_identity = (
        "plugin-marketplace:"
        + sha256(repository.manifest_url.encode("utf-8")).hexdigest()[:32]
    )

    def rule(target, level):
        return ObjectPermissionRuleDraft.model_validate(
            {
                "object": target.model_dump(mode="json"),
                "level": level,
                "lifetime": "continuing",
            }
        )

    rules = [
        rule(
            ServicePermissionObject(
                instance_id=str(LOCAL_INSTANCE_ID),
                owner=IMProfileOwner.instance().model_dump(mode="json"),
                service_identity=source_identity,
                endpoint_identity=repository.manifest_url,
            ),
            "read",
        )
    ]
    # An endpoint is its host and port, so both URLs may name one object.
    endpoints = {
        (parsed.hostname, parsed.port or 443)
        for parsed in map(urlsplit, (repository.manifest_url, repository.archive_url))
    }
    for host, port in sorted(endpoints):
        rules.append(
            rule(
                NetworkEndpointPermissionObject(
                    instance_id=str(LOCAL_INSTANCE_ID),
                    namespace=NetworkNamespace.HOST,
                    host=host,
                    port=port,
                ),
                "read",
            )
        )
    resources = HostFilesystemResources(None, instance_id=LOCAL_INSTANCE_ID)
    host_execution = False
    try:
        if cli_endpoint.startswith("host-cli:"):
            rules.append(
                rule(
                    ServicePermissionObject(
                        instance_id=str(LOCAL_INSTANCE_ID),
                        owner=IMProfileOwner.instance().model_dump(mode="json"),
                        service_identity=(
                            f"plugin-installed:{_REMOTE_SEARCH_SOURCE.value}"
                        ),
                        endpoint_identity=cli_endpoint,
                    ),
                    "read",
                )
            )
        else:
            target = resources.prepare_host_target(cli_endpoint)
            try:
                canonical = target.canonical_path
                rules.extend(
                    (
                        rule(
                            FilesystemPermissionObject.model_validate(
                                {
                                    **target.identity.model_dump(mode="json"),
                                    "extent": "exact",
                                }
                            ),
                            "read",
                        ),
                        rule(
                            executor.execution_environment(
                                instance_id=LOCAL_INSTANCE_ID, context_id=context_id
                            ),
                            "read_write",
                        ),
                        rule(
                            ServicePermissionObject(
                                instance_id=str(LOCAL_INSTANCE_ID),
                                owner=IMProfileOwner.instance().model_dump(mode="json"),
                                service_identity=(
                                    f"plugin-installed:{_REMOTE_SEARCH_SOURCE.value}"
                                ),
                                endpoint_identity=canonical,
                            ),
                            "read",
                        ),
                    )
                )
            finally:
                target.close()
            host_execution = True
    finally:
        resources.close()
    # Search and capture already hold the marketplace service and network
    # endpoints. install_remote is a plugin-change leaving. The binding rule
    # stays stored; always-allow of that package admits the install. A host
    # CLI launch is shell.external, which the stored execution rule does not
    # admit.
    leavings = (("shell-external", "host"),) if host_execution else ()
    await _grant_bindings(
        operator,
        created,
        names=("remote-tool",),
        extra=tuple(rules),
        also_allow=leavings,
    )


@asynccontextmanager
async def _catalog_host(*, store_root, monkeypatch, responses):
    async with scripted_inference(store_root, monkeypatch, responses) as inference:
        async with open_lane_host(store_root) as host:
            yield host.sdk, inference, host.http


async def _agent_report(
    store_root: Path,
    completed: RunOutcome,
    *,
    context: str,
    name: str = "report.json",
) -> dict:
    payload = await read_test_contextdir_file(
        store_root, ContextId(completed.context_id), name
    )
    return json_object(json.loads(payload.decode("utf-8")), context=context)


_PLUGIN_LIFECYCLE_PROGRAM = execute_python_turn(
    "Executing the durable Context plugin binding lifecycle.",
    """# The operator grants Catalog mutation and this Context's exact package binding.
draft = await workspace.plugins.dev.new("agent-lifecycle-plugin", "1.0.0")
installed = await workspace.plugins.install(draft["path"])
binding = await workspace.plugins.enable("agent-lifecycle-plugin", "1.0.0")
catalog_after_install = await workspace.plugins.list()
checked_out = await workspace.plugins.dev.checkout("plugin", "0.1.0")
configured = await workspace.plugins.configure("agent-lifecycle-plugin", params={})
disabled = await workspace.plugins.disable("agent-lifecycle-plugin")
report = {
    "binding": binding,
    "package_count": len(catalog_after_install["packages"]),
    "checked_out": checked_out,
    "configured": configured,
    "disabled": disabled,
}
from pathlib import Path
import json
(Path(me.agentdir) / "plugin-lifecycle.json").write_text(json.dumps(report), encoding="utf-8")""",
)

_WORKSPACE_APP_PROGRAM = execute_python_turn(
    "Build, pack, install and check out an App in the workspace.",
    """import json
from pathlib import Path

draft = await workspace.plugins.dev.new("workspace-app", "1.0.0")
packed = await workspace.plugins.dev.pack(draft["path"])
installed = await workspace.plugins.install(packed["path"])
Path(draft["path"]).rename(Path(me.agentdir) / "original-draft")
checked_out = await workspace.plugins.dev.checkout(installed["name"], installed["version"])
report = {
    "installed": installed["name"],
    "archive": Path(packed["path"]).relative_to(me.agentdir).as_posix(),
    "checkout_matches": json.loads((Path(checked_out["path"]) / "plugin.json").read_bytes())
        == json.loads((Path(me.agentdir) / "original-draft/plugin.json").read_bytes()),
}
"""
    + written_report_return(),
)


@pytest.mark.anyio
@local_launch_effect(
    LaunchEffect.PREPARED_RUNTIME,
    reason="The scripted Agent uses the prepared sandbox to exercise Plugin tools. Only bytes of the temporary workspace App archive and its members are interpolated as Python literals to supply the Personal Agent with valid package inputs.",
)
async def test_personal_refuses_app_authoring_and_still_installs_a_skill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root, monkeypatch, (_WORKSPACE_APP_PROGRAM,)
    ) as inference:
        async with open_lane_host(store_root) as host:
            completed = await execute_agent_program(
                host.sdk,
                "Build a workspace App",
                inference=inference,
                operator=host.http,
                configure_created=partial(
                    _grant_bindings, host.http, names=("workspace-app",)
                ),
            )
            workspace_id = ContextId(completed.context_id)
            workspace_report = await read_written_json_object(
                store_root, workspace_id, context="workspace App authoring"
            )
            assert workspace_report["installed"] == "workspace-app"
            assert workspace_report["checkout_matches"] is True
            archive = await read_test_contextdir_file(
                store_root, workspace_id, str(workspace_report["archive"])
            )
            with ZipFile(BytesIO(archive)) as package:
                members = {name: package.read(name) for name in package.namelist()}

            personal = await personal_context_id(host)
            await _grant_context_bindings(
                host.http, personal, names=("workspace-app", "personal-review")
            )
            inference.enqueue_response(
                execute_python_turn(
                    "Try App authoring from Personal and install a local Skill.",
                    rf"""from pathlib import Path

source = Path(me.agentdir) / "incoming-app"
for name, data in {members!r}.items():
    target = source / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
zip_path = Path(me.agentdir) / "incoming-app.zip"
zip_path.write_bytes({archive!r})
calls = (
    ("new", workspace.plugins.dev.new, ("personal-app", "1.0.0")),
    ("checkout", workspace.plugins.dev.checkout, ("workspace-app", "1.0.0")),
    ("pack", workspace.plugins.dev.pack, (str(source),)),
    ("install_source", workspace.plugins.install, (str(source),)),
    ("install_zip", workspace.plugins.install, (str(zip_path),)),
)
refusals = {{}}
for name, tool, arguments in calls:
    try:
        await tool(*arguments)
    except OperationFailure as failure:
        refusals[name] = [
            failure.error.category.value, failure.error.code, failure.error.expected, str(failure)
        ]
    else:
        refusals[name] = None

skill_path = Path(me.agentdir) / "personal-review"
skill_path.mkdir()
(skill_path / "SKILL.md").write_text(
    "---\nname: personal-review\ndescription: Review a draft.\n---\n\nReview the draft.\n"
)
installed = await workspace.plugins.install(str(skill_path))
manuals = {{}}
for name in ("workspace.plugins.dev", "workspace.plugins.dev.new",
             "workspace.plugins.dev.checkout", "workspace.plugins.dev.pack",
             "workspace.plugins.install"):
    manuals[name] = str(await man(name))
report = {{"refusals": refusals, "installed": installed["name"], "manuals": manuals}}
""",
                )
            )
            inference.enqueue_response(
                execute_python_turn(
                    "Save the observed calls and manuals.",
                    written_report_return(return_value=None),
                )
            )
            await converse(host, personal, "Try the App tools from Personal.")
            report = await read_written_json_object(
                store_root, ContextId(personal), context="Personal App authoring"
            )

    refusals = json_field(report, "refusals", context="Personal App authoring")
    for name in ("new", "checkout", "pack", "install_source", "install_zip"):
        refusal = as_list(refusals[name], description=name)
        assert refusal[:3] == ["external", "kernel_operation_refused", True], refusal
    assert report["installed"] == "personal-review"


_BARE_SKILL_PREPARE_PROGRAM = execute_python_turn(
    "Installing one standard Skill directory from the Context private directory.",
    '''from pathlib import Path

skill_path = str(Path(me.agentdir) / "imports" / "review-code")
skill_root = Path(skill_path)
skill_root.mkdir(parents=True, exist_ok=True)
(skill_root / "SKILL.md").write_text(
    """---
name: review-code
description: Review a proposed code change.
metadata:
  version: 1.0.0
  when_to_use: Use when a task asks for code review.
---

# Review Code

Use the repository evidence and report concrete findings.
""",
    encoding="utf-8")
# Catalog admission and the exact durable binding are independently granted.
installed_skill_package = await workspace.plugins.install(skill_path)
skill_binding = await workspace.plugins.enable(
    installed_skill_package["name"],
    installed_skill_package["version"])
frozen_skills = await skill.list()
report = {
    "installed": installed_skill_package,
    "binding": skill_binding,
    "frozen_skill_names": [item["name"] for item in frozen_skills],
}
import json
(Path(me.agentdir) / "report.json").write_text(json.dumps(report), encoding="utf-8")
True  # perdura-test: report returned''',
)

_BARE_SKILL_ACTIVATE_PROGRAM = execute_python_turn(
    "Activating the newly effective Skill for this Run.",
    """available_skills = await skill.list()
matching_review_skills = [
    item for item in available_skills if item["name"] == "review-code"
]
if len(matching_review_skills) != 1:
    # Raised rather than returned as a diagnostic payload: a conditional
    # return would fail the Step at that line instead of finishing the Run,
    # and the sibling check below already reports its
    # diagnostic this way.
    catalog = await workspace.plugins.list()
    raise RuntimeError(
        "review-code Skill is absent after Context binding: "
        f"matches={matching_review_skills!r} catalog={catalog!r}"
    )
review_skill = matching_review_skills[0]
if review_skill["state"] != "inactive":
    raise RuntimeError(f"New Skill must begin inactive: {review_skill!r}")
activated_review_skill = await skill.activate("review-code",)""",
)

_BARE_SKILL_USE_PROGRAM = execute_python_turn(
    "Using the Skill in the Step after activation.",
    """visible_skills = await skill.list()
active_review_skill = next(item for item in visible_skills if item["name"] == "review-code")
report = {
    "skill_name": active_review_skill["name"],
    "skill_state": active_review_skill["state"],
    "activation_state": activated_review_skill["state"],
}
from pathlib import Path
import json
(Path(me.agentdir) / "activation-report.json").write_text(json.dumps(report), encoding="utf-8")
True  # perdura-test: report returned""",
)

_SKILL_AND_SHELL_PROGRAM = execute_python_turn(
    "Executing the Skill and Shell operations supported by this Run.",
    """skills_before = await skill.list()
inactive_skill = next(item for item in skills_before if item["state"] == "inactive")
activated_skill = await skill.activate(inactive_skill["name"])
skills_active = await skill.list()
deactivated_skill = await skill.deactivate(inactive_skill["name"])
skills_after = await skill.list()

namespace_value = "a value whose rendered excerpt may need widening"

session = await shell.new_session()
launched = await session.spawn(["true"]).handle()
report = {
    "skill_name": inactive_skill["name"],
    "activated_skill": activated_skill,
    "active_state": next(
        item["state"] for item in skills_active if item["name"] == inactive_skill["name"]
    ),
    "deactivated_skill": deactivated_skill,
    "final_state": next(
        item["state"] for item in skills_after if item["name"] == inactive_skill["name"]
    ),
    "invocation_id": launched.invocation_id,
    "spawn_handle_type": type(launched).__name__,
}
from pathlib import Path
import json
(Path(me.agentdir) / "skill-and-shell.json").write_text(json.dumps(report), encoding="utf-8")""",
)

_PLUGIN_REMOTE_DISCOVERY_PROGRAM = execute_python_turn(
    "Discovering and importing one external marketplace Plugin candidate.",
    """discovery = await workspace.plugins.search(source="codex")
ready = [
    item
    for item in discovery["candidates"]
    if item["status"] in ("ready", "checked_at_import")
]
candidate = ready[0]
installed = await workspace.plugins.install_remote(candidate["candidate_id"])
report = {
    "ready_count": len(ready),
    "candidate_source": str(candidate["source"]),
    "candidate_kind": str(candidate["kind"]),
    "candidate_name": candidate["name"],
    "candidate_status": str(candidate["status"]),
    "installed_name": installed["name"],
    "installed_status": str(installed["status"]),
}
from pathlib import Path
import json
(Path(me.agentdir) / "report.json").write_text(json.dumps(report), encoding="utf-8")
True  # perdura-test: report returned""",
)

_SUSPEND_PROGRAM = execute_python_turn(
    "No work remains until another message arrives.",
    """await suspend()
raise RuntimeError("code after suspend must not execute")""",
)

_SWALLOWED_SUSPEND_PROGRAM = execute_python_turn(
    "No work remains until another message arrives.",
    """try:
    await suspend()
except BaseException as exc:
    swallowed = type(exc).__name__""",
)

_RESUME_PROGRAM = execute_python_turn(
    "The external wake-up is now actionable.",
    """{"resumed_after_suspend": True}  # perdura-test: report returned""",
)

_MOVED_MODULES_PROGRAM = execute_python_turn(
    "Calling the Plugin tools where the workspace binds them.",
    """tool_names = (
    "list", "search", "install", "install_remote", "remove",
    "new", "pack", "checkout",
    "schema", "read", "configure", "list", "store")

def bound(owner):
    return sorted(name for name in tool_names if hasattr(owner, name))

draft = await workspace.plugins.dev.new("moved-module-plugin", "1.0.0")
installed = await workspace.plugins.install(draft["path"])
catalog = await workspace.plugins.list()
try:
    runtime
    runtime_bound = True
except NameError:
    runtime_bound = False
report = {
    "bound": {
        "runtime": runtime_bound,
        "workspace.plugins": bound(workspace.plugins),
        "workspace.plugins.dev": bound(workspace.plugins.dev),
        "packages": bound(me.packages),
        "settings": bound(workspace.settings),
        "secrets": bound(workspace.secrets),
        "context": bound(me.context),
    },
    "installed": installed["name"],
    "listed": installed["name"] in [row["name"] for row in catalog["packages"]],
}
from pathlib import Path
import json
(Path(me.agentdir) / "moved-modules.json").write_text(json.dumps(report), encoding="utf-8")""",
)

_WEATHER_INSTALL_PROGRAM = execute_python_turn(
    "Install the package and wait for the next message.",
    """draft = await workspace.plugins.dev.new("weather", "1.0.0")
installed = await workspace.plugins.install(draft["path"])
await workspace.plugins.disable("weather",)
"""
    + PARK_PROGRAM,
)

_WEATHER_REMOVE_PROGRAM = execute_python_turn(
    "Try to remove the package from the shared catalog.",
    """try:
    removed = await instance.plugins.remove("weather", "1.0.0")
except Exception as error:
    removed = {"refused": type(error).__name__}""",
)

_WEATHER_RETURN_PROGRAM = execute_python_turn(
    "Return the removal result.", written_report_return("removed")
)


@pytest.mark.anyio
async def test_a_context_keeps_its_plugin_permission_across_restart_and_removes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "context-removal-permission-restart"
    allowed_removal = _catalog_permissions()
    async with scripted_inference(
        store_root,
        monkeypatch,
        (_WEATHER_INSTALL_PROGRAM, _WEATHER_REMOVE_PROGRAM, _WEATHER_RETURN_PROGRAM),
    ) as inference:
        first_app = create_test_http_app(store_root)
        async with first_app.router.lifespan_context(first_app):
            first_state = host_server_state(first_app)
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=first_app),
                token=http_app_token(first_app),
            ) as client:
                async with httpx.AsyncClient(
                    base_url="http://perdura.test",
                    transport=httpx.ASGITransport(app=first_app),
                    headers={"Authorization": f"Bearer {http_app_token(first_app)}"},
                ) as operator:

                    async def configure(created):
                        await _grant_bindings(operator, created, names=("weather",))

                    created = await create_agent_context(
                        client,
                        "install weather, then wait to remove it",
                        sandbox=SandboxMode.WORKSPACE_WRITE,
                        permissions=allowed_removal,
                        inference=inference,
                        configure_created=configure,
                        idempotency_key="context:removal-across-restart",
                        operator=operator,
                    )
                owner = ContextId(created.context_id)
                parked = await wait_for_context_state(
                    first_state,
                    context_id=owner,
                    predicate=lambda state: _parked(state)
                    and len(state.code_runs.settled) == 1,
                    what="the installation execution to park",
                )
                first_inferences = inference_read_facts(parked)
        second_app = create_test_http_app(store_root)
        async with second_app.router.lifespan_context(second_app):
            second_state = host_server_state(second_app)
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=second_app),
                token=http_app_token(second_app),
            ) as client:
                # Disable before restarting so the removing Run does not select
                # the package it is about to remove from the shared Catalog.
                assert "weather" in parked.record.declarations.disabled_plugins
                expected_binding = PluginBindingPermissionObject(
                    instance_id=str(LOCAL_INSTANCE_ID),
                    context_id=str(owner),
                    package_name="weather",
                ).model_dump(mode="json")
                [binding_rule] = [
                    rule
                    for rule in parked.record.declarations.permissions.rules
                    if rule.object.model_dump(mode="json") == expected_binding
                ]
                assert binding_rule.level.value == "read_write"
                assert binding_rule.lifetime.value == "continuing"
                restored = await second_state.services.runtime.context_snapshot(owner)
                # Startup copies a leaving rule into always-allow and does not
                # keep that rule as a second authority. Removal still uses the
                # stored plugin-change grant.
                assert all(
                    rule.object.model_dump(mode="json") != expected_binding
                    for rule in restored.record.declarations.permissions.rules
                )
                assert any(
                    entry.kind is EscalationKind.PLUGIN_CHANGE
                    and entry.target == "weather"
                    for entry in second_state.services.runtime.state.settings.always_allow
                )
                assert "weather" in restored.record.declarations.disabled_plugins
                sent = await client.channels.send_message(
                    SdkContextId(str(owner)),
                    ChannelId(created.channel_id),
                    MessageRequest(message="remove weather now"),
                    idempotency_key=IdempotencyKey(
                        "message:remove-weather-after-restart"
                    ),
                )
                async with httpx.AsyncClient(
                    base_url="http://perdura.test",
                    transport=httpx.ASGITransport(app=second_app),
                ) as dashboard:
                    directory = await dashboard.get("/ui-api/v1/workspaces")
                assert isinstance(sent, Success), (
                    f"{sent!r}; directory={directory.text}"
                )
                settled = await wait_for_context_state(
                    second_state,
                    context_id=owner,
                    predicate=lambda state: _parked(state)
                    and len(state.code_runs.settled) == 3,
                    what="the removal and its report to settle",
                )
                assert all(
                    item.outcome is CodeRunOutcome.SUCCEEDED
                    for item in settled.code_runs.settled
                ), settled.code_runs.settled
                # Removing from the shared catalog changes the instance, which
                # only Personal does on the person's card.
                removed = await read_written_json_object(
                    store_root, owner, context="catalog removal from a Context"
                )
                assert set(removed) == {"refused"}, removed
                # The message woke new inferences; the parked ones stay as they ended.
                later = inference_read_facts(settled)
                assert later[: len(first_inferences)] == first_inferences
                assert len(later) > len(first_inferences)
                interactions = await client.channels.list_messages(
                    SdkContextId(str(owner)),
                    ChannelId(created.channel_id),
                    kind="interaction_request",
                )
                assert isinstance(interactions, Success), interactions
                assert interactions.unwrap().messages == []
    # Install, its settlement, the woken removal, its settlement, the return.
    assert inference.request_count == 5


# One Step, so every operation reads back the state it just changed.
_STOP_WHAT_IS_STOPPED_PROGRAM = execute_python_turn(
    "Stopping what is already stopped.",
    """def refused(error):
    return {"refused": type(error).__name__}

subscription = await events.subscribe(
    source=events.source.timer.every(3600, max_fires=3)
)
cancelled_item = await work.create(
    goal="an item to cancel twice", refs=[opening_request], done_when=["never"]
)
completed_item = await work.create(
    goal="an item to complete then cancel", refs=[opening_request], done_when=["done"]
)
await completed_item.start()
inactive_skill = next(
    item["name"] for item in await skill.list() if item["state"] == "inactive"
)
report = {
    "unsubscribe": [await subscription.unsubscribe(), await subscription.unsubscribe()],
    "cancel": [
        (await cancelled_item.cancel())["phase"],
        (await cancelled_item.cancel())["phase"],
    ],
    "cancel_completed": [
        (await completed_item.complete())["phase"],
        (await completed_item.cancel())["phase"],
    ],
    "skill": (await skill.deactivate(inactive_skill))["state"],
    "plugin_disabled": next(item["disabled"] for item in (await workspace.plugins.disable("tool-shell"))["bindings"] if item["name"] == "tool-shell"),
}
try:
    report["skill_unknown"] = await skill.deactivate("no-such-skill")
except OperationFailed as error:
    report["skill_unknown"] = refused(error)
await workspace.secrets.store("stopped_context_key", "context-value")
report["secret_names"] = [
    item["name"]
    for item in await workspace.secrets.list()
    if item["name"].startswith("stopped_")
]
from pathlib import Path
import json
(Path(me.agentdir) / "already-stopped.json").write_text(json.dumps(report), encoding="utf-8")
True  # perdura-test: report returned""",
    opening_reference=True,
)

# The four lifecycle programs are consecutive Steps of one Context execution: each Step writes its own
# report and ends without a return, so the next program is the next Step. The
# already-stopped program disables tool-shell and returns, so it runs last.
_LIFECYCLE_CHAIN = (
    ("plugin-lifecycle", _PLUGIN_LIFECYCLE_PROGRAM),
    ("moved-modules", _MOVED_MODULES_PROGRAM),
    ("skill-and-shell", _SKILL_AND_SHELL_PROGRAM),
    ("already-stopped", _STOP_WHAT_IS_STOPPED_PROGRAM),
)


async def _lifecycle_chain_observation(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    async with _catalog_host(
        store_root=store_root,
        monkeypatch=monkeypatch,
        responses=tuple(program for _, program in _LIFECYCLE_CHAIN),
    ) as (client, _inference, operator):
        completed = await execute_agent_program(
            client,
            "exercise the Context plugin, Skill and Shell lifecycles in turn",
            sandbox=SandboxMode.WORKSPACE_WRITE,
            permissions=_catalog_permissions(),
            inference=_inference,
            operator=operator,
            configure_created=partial(
                _grant_bindings,
                operator,
                # Always-allow admits install and enable. Catalog read does not.
                names=("agent-lifecycle-plugin", "moved-module-plugin", "tool-shell"),
            ),
        )
        assert completed.status.value == "returned", completed
        assert completed.error is None
        reports: JsonObject = {
            facet: await _agent_report(
                store_root, completed, context=f"{facet} output", name=f"{facet}.json"
            )
            for facet, _ in _LIFECYCLE_CHAIN
        }
        outcomes = sorted(
            [operation, outcome]
            for operation, outcome in await tool_call_outcomes(store_root, completed)
        )
    return json_object(
        {
            "context_id": str(completed.context_id),
            "reports": reports,
            "outcomes": outcomes,
        },
        context="catalog lifecycle observation",
    )


async def _lifecycle_chain(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> JsonObject:
    return await observed_once(
        module_temp_root,
        "catalog-lifecycle-chain",
        lambda attempt_root: _lifecycle_chain_observation(attempt_root, monkeypatch),
    )


async def _chain_report(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, facet: str
) -> JsonObject:
    observation = await _lifecycle_chain(module_temp_root, monkeypatch)
    return json_field(
        json_field(observation, "reports", context="lifecycle chain"),
        facet,
        context="lifecycle chain",
    )


@pytest.mark.anyio
@pytest.mark.xdist_group("catalog-lifecycle-chain")
async def test_plugin_public_lifecycle_executes_through_agent_callables(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    observation = await _lifecycle_chain(module_temp_root, monkeypatch)
    report = await _chain_report(module_temp_root, monkeypatch, "plugin-lifecycle")
    assert int(report["package_count"]) >= 1
    checked_out = json_field(report, "checked_out", context="plugin lifecycle")
    assert str(checked_out["path"]).endswith("/plugins/plugin")
    configured = json_field(report, "configured", context="plugin lifecycle")
    assert configured["context_id"] == observation["context_id"]
    binding = json_field(report, "binding", context="plugin lifecycle")
    disabled = json_field(report, "disabled", context="plugin lifecycle")
    binding_rows = [
        as_dict(item, description="Context plugin binding")
        for item in as_list(binding["bindings"], description="Context plugin bindings")
    ]
    disabled_rows = [
        as_dict(item, description="disabled Context plugin binding")
        for item in as_list(
            disabled["bindings"], description="disabled Context plugin bindings"
        )
    ]
    assert (
        next(
            item["disabled"]
            for item in binding_rows
            if item["name"] == "agent-lifecycle-plugin"
        )
        is False
    )
    assert (
        next(
            item["disabled"]
            for item in disabled_rows
            if item["name"] == "agent-lifecycle-plugin"
        )
        is True
    )


@pytest.mark.anyio
@pytest.mark.xdist_group("catalog-lifecycle-chain")
async def test_a_step_reaches_the_plugin_tools_and_me_packages(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plugin tools bind under workspace.plugins, packages on me; no runtime."""

    observation = await _lifecycle_chain(module_temp_root, monkeypatch)
    report = await _chain_report(module_temp_root, monkeypatch, "moved-modules")
    bound = json_field(report, "bound", context="moved modules")
    assert {"install", "install_remote", "list", "search"} <= set(
        bound["workspace.plugins"]
    )
    # Catalog removal changes the instance: it is Personal's instance.plugins.remove.
    assert "remove" not in set(bound["workspace.plugins"])
    assert {"checkout", "new", "pack"} <= set(bound["workspace.plugins.dev"])
    assert bound["runtime"] is False
    assert {"install", "list", "remove"} <= set(bound["packages"])
    assert {"schema", "read", "configure"} <= set(bound["settings"])
    assert {"list", "store"} <= set(bound["secrets"])
    assert not {"settings", "secrets", "configure", "submit"} & set(bound["context"])

    assert report["installed"] == "moved-module-plugin"
    assert report["listed"] is True
    outcomes = as_list(observation["outcomes"], description="tool call outcomes")
    assert {
        tuple(as_list(item, description="tool call outcome")) for item in outcomes
    } >= {
        ("workspace.plugins.dev.new", "succeeded"),
        ("workspace.plugins.install", "succeeded"),
        ("workspace.plugins.list", "succeeded"),
    }


@pytest.mark.anyio
@pytest.mark.xdist_group("catalog-lifecycle-chain")
async def test_skill_and_shell_callables_complete_the_public_lifecycle(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = await _chain_report(module_temp_root, monkeypatch, "skill-and-shell")
    assert report["skill_name"]
    assert report["active_state"] == "active"
    assert report["final_state"] == "inactive"
    assert (
        json_field(report, "activated_skill", context="skill lifecycle")["state"]
        == "active"
    )
    assert (
        json_field(report, "deactivated_skill", context="skill lifecycle")["state"]
        == "inactive"
    )
    assert report["invocation_id"]
    assert report["spawn_handle_type"] == "ShellInvocationHandle"


@pytest.mark.anyio
@pytest.mark.xdist_group("catalog-lifecycle-chain")
async def test_a_stop_of_what_is_already_stopped_answers_with_its_state(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repeated Context WorkItem, Event, Skill and Plugin changes return state.

    The Context secret listing includes its opaque binding name without
    returning the stored plaintext.
    """

    assert await _chain_report(module_temp_root, monkeypatch, "already-stopped") == {
        "unsubscribe": [{"status": "cancelled"}, {"status": "already_ended"}],
        "cancel": ["cancelled", "cancelled"],
        "cancel_completed": ["completed", "completed"],
        "skill": "inactive",
        "plugin_disabled": True,
        "skill_unknown": {"refused": "OperationFailed"},
        "secret_names": ["stopped_context_key"],
    }


@pytest.mark.anyio
async def test_remote_plugin_search_and_install_complete_through_agent_callables(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """workspace.plugins.search and workspace.plugins.install_remote admit a real external candidate.

    The real composite catalog probes the CLI and GitHub marketplace adapters.
    The marketplace adapter reads a local transport serving one downloadable
    Codex package and the CLI probe answers with non-JSON output, so the real
    marketplace candidate, signing, public Agent search, and remote
    installation run without a network call or a vendor CLI.
    """

    executors = []

    def open_observed_marketplace(*args, **kwargs):
        return open_github_marketplace_source(
            *args, **kwargs, transport=codex_marketplace_transport(name="remote-tool")
        )

    original_cli_init = InstalledCliCatalogSource.__init__

    def observe_cli_init(self, *args, **kwargs):
        original_cli_init(self, *args, **kwargs)
        executors.append(kwargs["host_cli"])

    monkeypatch.setattr(
        "perdura.bootstrap.host_runtime_services.open_github_marketplace_source",
        open_observed_marketplace,
    )
    monkeypatch.setattr(InstalledCliCatalogSource, "__init__", observe_cli_init)
    real_which = shutil.which

    def _fake_which(
        cmd: str, mode: int = os.F_OK | os.X_OK, path: str | None = None
    ) -> str | None:
        # Scoped to exactly the two CLI names this discovery probes: `shutil`
        # is one shared module, so patching `which` unscoped also breaks the
        # sandbox launcher's own use of it to resolve its own executables.
        if cmd in ("claude", "codex"):
            return "/bin/echo"
        return real_which(cmd, mode, path)

    monkeypatch.setattr(
        "perdura.infra.plugin.external_catalog.installed_cli_source.shutil.which",
        _fake_which,
    )
    store_root = tmp_path / "instance"
    async with _catalog_host(
        store_root=store_root, monkeypatch=monkeypatch, responses=()
    ) as (client, inference, operator):
        inference.enqueue_response(_PLUGIN_REMOTE_DISCOVERY_PROGRAM)
        completed = await execute_agent_program(
            client,
            "discover and import the external marketplace Plugin candidate",
            permissions=_catalog_permissions(),
            inference=inference,
            operator=operator,
            configure_created=partial(
                _grant_remote_sources, operator, executors=executors
            ),
        )

        assert completed.status.value == "returned", completed
        assert completed.error is None
        report = await _agent_report(
            store_root, completed, context="remote plugin discovery output"
        )
        assert report["ready_count"] == 1
        assert report["candidate_source"] == "codex"
        assert report["candidate_kind"] == "marketplace_package"
        assert report["candidate_name"] == "remote-tool"
        assert report["candidate_status"] == "checked_at_import"
        assert report["installed_name"] == "remote-tool"
        assert report["installed_status"] == "installed"


@pytest.mark.anyio
async def test_bare_skill_directory_reaches_subsequent_step_activation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (
            _BARE_SKILL_PREPARE_PROGRAM,
            _BARE_SKILL_ACTIVATE_PROGRAM,
            _BARE_SKILL_USE_PROGRAM,
        ),
    ) as inference:
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                async with httpx.AsyncClient(
                    base_url="http://perdura.test",
                    transport=httpx.ASGITransport(app=app),
                    headers={"Authorization": f"Bearer {http_app_token(app)}"},
                ) as operator:
                    completed = await execute_agent_program(
                        client,
                        "install and use the review-code Skill directory",
                        sandbox=SandboxMode.WORKSPACE_WRITE,
                        permissions=_catalog_permissions(),
                        inference=inference,
                        operator=operator,
                        configure_created=partial(
                            _grant_bindings_for_app, app, names=("review-code",)
                        ),
                    )
                assert completed.status.value == "returned", completed
                assert completed.error is None
                installed = await _agent_report(
                    store_root, completed, context="bare Skill installation output"
                )
                owner = ContextId(completed.context_id)
                before = state.services.runtime.resident_state(owner)
                first_execution = before.runs[-1].invocation.run_id
                listed = await client.channels.list_channels(SdkContextId(str(owner)))
                assert isinstance(listed, Success), listed
                channel = next(item for item in listed.unwrap().root if item.is_default)
                sent = await client.channels.send_message(
                    SdkContextId(str(owner)),
                    ChannelId(channel.channel_id),
                    MessageRequest(
                        message="activate and use the installed review-code Skill"
                    ),
                    idempotency_key=IdempotencyKey("message:activate-review-code"),
                )
                assert isinstance(sent, Success), sent
                after = await wait_for_context_state(
                    state,
                    context_id=owner,
                    predicate=lambda current: len(current.runs) == 2
                    and current.runs[-1].phase is RunPhase.SUCCEEDED,
                    what="the next execution to use the newly effective Skill",
                )
                assert after.runs[-1].invocation.run_id != first_execution
                steps = await read_test_context_steps(store_root, owner)
                assert len({step.run_id for step in steps}) == 2
                package = json_field(
                    installed, "installed", context="bare Skill installation"
                )
                assert package["name"] == "review-code"
                frozen_names = installed["frozen_skill_names"]
                assert isinstance(frozen_names, list)
                assert frozen_names.count(package["name"]) == 0
                binding = json_field(installed, "binding", context="bare Skill binding")
                rows = as_list(binding["bindings"], description="bare Skill bindings")
                selected = next(
                    as_dict(item, description="bare Skill binding")
                    for item in rows
                    if as_dict(item, description="bare Skill binding")["name"]
                    == package["name"]
                )
                assert selected["disabled"] is False
                report = await _agent_report(
                    store_root,
                    completed,
                    context="bare Skill lifecycle output",
                    name="activation-report.json",
                )
                assert report == {
                    "skill_name": "review-code",
                    "skill_state": "active",
                    "activation_state": "active",
                }


async def _suspend_then_message(
    root: Path, monkeypatch: pytest.MonkeyPatch, program: str
) -> None:
    async with scripted_inference(
        root, monkeypatch, (program, _RESUME_PROGRAM)
    ) as inference:
        app = create_test_http_app(root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            async with Client.connect(
                "http://perdura.test",
                transport=httpx.ASGITransport(app=app),
                token=http_app_token(app),
            ) as client:
                result = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="wait for the external Context wake-up",
                        spec=ContextCreateSpec(
                            model_id="fake-model",
                            mcp_servers=[],
                        ),
                    ),
                    idempotency_key=IdempotencyKey("context:suspend-public-lifecycle"),
                )
                assert isinstance(result, Success), result
                created = result.unwrap()
                owner = ContextId(created.context_id)
                parked = await wait_for_context_state(
                    state,
                    context_id=owner,
                    predicate=lambda current: bool(current.runs)
                    and current.runs[-1].phase is RunPhase.WAITING,
                    what="the Context's first execution to suspend",
                )
                assert inference.request_count == 1
                first_execution = parked.runs[-1].invocation.run_id
                sent = await client.channels.send_message(
                    SdkContextId(str(owner)),
                    ChannelId(created.channel_id),
                    MessageRequest(message="resume now"),
                    idempotency_key=IdempotencyKey("message:resume-suspended-context"),
                )
                assert isinstance(sent, Success), sent
                completed = await wait_for_context_completion(
                    client, SdkContextId(str(owner))
                )
                assert isinstance(completed, Success), completed
                report = completed.unwrap()
                assert report.status.value == "returned", report
                assert report.error is None
                assert report.output == {"resumed_after_suspend": True}
                settled = state.services.runtime.resident_state(owner)
                assert len(settled.runs) == 2
                assert settled.run(first_execution).phase is RunPhase.WAITING
                assert settled.runs[-1].invocation.run_id != first_execution
                assert settled.runs[-1].phase is RunPhase.SUCCEEDED
    assert inference.request_count == 2


@pytest.mark.anyio
async def test_suspend_retains_context_work_until_an_external_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _suspend_then_message(tmp_path / "instance", monkeypatch, _SUSPEND_PROGRAM)


@pytest.mark.anyio
async def test_an_agent_cannot_swallow_its_own_suspend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _suspend_then_message(
        tmp_path / "instance", monkeypatch, _SWALLOWED_SUSPEND_PROGRAM
    )


pytestmark = pytest.mark.contract_family("runtime.plugins")
