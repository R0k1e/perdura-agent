"""A Plugin that Perdura does not ship costs an owner only while it may hold something.

Two Workspaces each bind a package that keeps a task open in the Host. Bound
and unused, both rest and a Host start leaves them closed. Used, the one whose
driver says nothing about its task stays open, because closing would end it.
The other lists its task, so the Host closes the task with the code that left
it, and then the Workspace.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.conversation_runs import permitted_personal_context
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.resident_contexts import ObservedResidency, answer, rest_after
from perdura.infra.plugin.package_archive import build_canonical_plugin_package
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio

_REST_SECONDS = 0.5
_PACKAGE = """
import asyncio
from pathlib import Path

from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.declarations import (
    PluginToolSurfaceDeclaration,
    kernel_registrar_document,
)
from perdura.abi.plugin.host_ports import (
    KernelPreparationBinding,
    PreparedEffect,
    kernel_op,
)
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.plugin.resource_driver import HeldResource
from perdura.abi.tool.definition import Tool, tool_contract
from perdura.abi.tool.specification import (
    CallableExecutionKind,
    CallableExecutionSpec,
    ToolCallKind,
    ToolGist,
    ToolReturnKind,
    ToolTier,
)
from pydantic import BaseModel, ConfigDict

def _contract(name):
    return tool_contract(
        name=f"keeper_{name}",
        description=f"Keeper {name}.",
        signature=f"await keeper_{name}() -> str",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({f"keeper.{name}"}),
        ),
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        tier=ToolTier.SIGNED,
        result_authority=MessageAuthority.RUNTIME,
    )

class Start(Tool):
    contract = _contract("start")

    async def __call__(self) -> str:
        return await get_sandbox_ctx().sys_call("keeper.start", {})

class Look(Tool):
    contract = _contract("look")

    async def __call__(self) -> str:
        return await get_sandbox_ctx().sys_call("keeper.look", {})

class Nothing(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

def _prepared(name):
    async def prepare(driver, args, ctx):
        own = PermissionRequirement(
            object=ContextPermissionObject(
                instance_id=ctx.instance_id, context_id=ctx.context_id
            ),
            level=PermissionLevel.READ,
        )
        return PreparedEffect(
            provider_input=Nothing(),
            _execute=lambda _, ctx: getattr(driver, name)(args, ctx),
            requirements=(own,),
            ownership=(own,),
        )

    return prepare

class SilentDriver:
    def __init__(self):
        self.task = None

    @classmethod
    def declared(cls):
        return tuple(
            kernel_op(
                f"keeper.{name}",
                getattr(cls, name),
                prepare=KernelPreparationBinding(
                    _prepared(name), owner_type=SilentDriver
                ),
            )
            for name in ("start", "look")
        )

    def ops(self):
        return tuple(operation.bind_to(self) for operation in self.declared())

    def note(self, word):
        with Path(__NOTES__).open("a") as notes:
            notes.write(word + "\\n")

    async def start(self, args, ctx):
        self.task = asyncio.create_task(asyncio.Event().wait())
        self.note("started")
        return "started"

    async def look(self, args, ctx):
        self.note("nothing" if self.task is None else "running")
        return "looked"

    async def shutdown(self):
        if self.task is not None:
            self.task.cancel()
            self.note("lost")

class ListingDriver(SilentDriver):
    def held_by(self, *, context_id):
        if self.task is None:
            return ()
        return (HeldResource(handle_type="keeper", identity=(("id", "one"),)),)

    async def release_held(self, resource, *, context_id):
        self.task.cancel()
        self.task = None
        self.note("closed")

def build(ctx):
    return __DRIVER__()

def register(ctx):
    ctx.declare_tool_surface(
        PluginToolSurfaceDeclaration(
            tools=(Start, Look),
            kernel_op_registrars=(
                kernel_registrar_document(
                    PluginCallableReference(
                        module="dev.perdura/plugin.py", attribute="build"
                    ),
                    SilentDriver.declared(),
                ),
            ),
        )
    )
"""


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only a repr-quoted notes path and one of two fixed driver names enter the fixed package source.",
)
def _package(root: Path, name: str, driver: str) -> bytes:
    source = root / name
    (source / "dev.perdura").mkdir(parents=True)
    (source / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
                "name": name,
                "version": "1.0.0",
                "description": "Keeps a task open",
                "extensions": {
                    "dev.perdura": {
                        "abi": 1,
                        "entrypoint": "dev.perdura/plugin.py:register",
                    }
                },
            }
        )
    )
    (source / "dev.perdura" / "plugin.py").write_text(
        _PACKAGE.replace("__NOTES__", repr(str(root / f"{name}.notes"))).replace(
            "__DRIVER__", driver
        )
    )
    return build_canonical_plugin_package(source).content


async def _workspace_with(host: LaneHost, name: str, package: bytes) -> ContextId:
    admitted = await host.http.post(
        "/ui-api/v1/plugins/package",
        files={"file": ("package.zip", package, "application/zip")},
        headers=headers(f"admit-{name}", f"admit-{name}"),
    )
    assert admitted.status_code == 200, admitted.text
    created = await host.http.post(
        "/ui-api/v1/contexts",
        json={"name": name},
        headers=headers(f"create-{name}", f"create-{name}"),
    )
    assert created.status_code == 200, created.text
    context_id = str(created.json()["context_id"])
    plugins = f"/ui-api/v1/contexts/{context_id}/plugins"
    current = await host.http.get(plugins)
    assert current.status_code == 200, current.text
    bound = await host.http.patch(
        f"{plugins}/{name}/binding",
        json={
            "expected_revision": current.json()["revision"],
            "decision": "bind",
            "version": "1.0.0",
        },
        headers=headers(f"bind-{name}", f"bind-{name}"),
    )
    assert bound.status_code == 200, bound.text
    return ContextId(context_id)


async def test_only_a_plugin_that_may_hold_something_keeps_its_workspace_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    residency = ObservedResidency(monkeypatch)
    store = tmp_path / "instance"
    rest_after(store, _REST_SECONDS)
    packages = {
        "silent-keeper": _package(tmp_path, "silent-keeper", "SilentDriver"),
        "listing-keeper": _package(tmp_path, "listing-keeper", "ListingDriver"),
    }

    def told(name: str) -> list[str]:
        return (tmp_path / f"{name}.notes").read_text().split()

    async with scripted_inference(store, monkeypatch, ("Noted.",) * 12) as inference:
        async with open_lane_host(store) as host:
            await permitted_personal_context(host)
            silent, listing = [
                await _workspace_with(host, name, package)
                for name, package in packages.items()
            ]
            for context_id in (silent, listing):
                await answer(host, context_id, "Hello")
                await residency.rests(host, context_id)

        residency.next_host()
        async with open_lane_host(store) as host:
            await residency.started()
            assert not residency.opened[silent] and not residency.opened[listing]
            rested: dict[ContextId, int] = {}
            for context_id, name in ((silent, "silent"), (listing, "listing")):
                inference.answer_when(
                    f"use-the-{name}-one",
                    execute_python_turn("Start it.", "await keeper_start()"),
                )
                await answer(host, context_id, f"use-the-{name}-one")
                # It may have rested between its opening and the message.
                rested[context_id] = residency.closed[context_id]
            await residency.rests(host, listing)
            assert told("listing-keeper") == ["started", "closed"]

            await residency.keeps(silent)
            assert residency.resident(host, silent)
            assert told("silent-keeper") == ["started"]
            inference.answer_when(
                "look-again",
                execute_python_turn("Look.", "await keeper_look()"),
            )
            await answer(host, silent, "look-again")
            await residency.keeps(silent)
            assert residency.closed[silent] == rested[silent]
            assert told("silent-keeper") == ["started", "running"]
