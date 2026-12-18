"""``me``: the Context that every CodeRun of one resident process runs in.

One object serves every CodeRun of the process. The Host sends the Context's
binding with each CodeRun start and the object takes it before that CodeRun's
code runs, so a parent Channel opened since the last start is already there.
"""

from __future__ import annotations

from pathlib import Path

from perdura.abi.json import JsonObject
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.infra.runtime.sandbox.context_handles import (
    build_dashboard_handle,
    build_parent_channel_handle,
)
from perdura.kernel.execution.handle_registry import resolve_declared_handle_class
from perdura.kernel.execution.namespace_state import (
    CodeRunContextBinding,
    StepDashboardHandle,
    StepParentChannelHandle,
)
from perdura.kernel.execution.runtime_context import StepSettingsBinding
from pydantic import TypeAdapter

_JSON_OBJECT = TypeAdapter(JsonObject)


class CodeRunMe:
    """The Context's own Handles, directories and settings, read as ``me``."""

    context: AgentHandle
    dashboard: StepDashboardHandle
    parent: StepParentChannelHandle | None
    workspace: Path
    agentdir: Path
    userdir: Path
    settings: StepSettingsBinding

    def __init__(self, binding: CodeRunContextBinding) -> None:
        self.bind(binding)

    def bind(self, binding: CodeRunContextBinding) -> None:
        """Take the Context's binding as of the CodeRun about to start."""

        handle = resolve_declared_handle_class("AgentHandle").model_validate(
            {"context_id": binding.context_id, "goal": binding.goal}
        )
        if not isinstance(handle, AgentHandle):
            raise TypeError("Declared AgentHandle lacks its native Context identity")
        self.context = handle
        self.dashboard = build_dashboard_handle(
            str(binding.dashboard_channel_id), binding.context_id
        )
        self.parent = build_parent_channel_handle(binding.parent)
        self.workspace = binding.workspace
        self.agentdir = binding.agentdir
        self.userdir = binding.userdir
        self.settings = binding.settings

    async def history(
        self,
        *,
        limit: int = 20,
        before: str | None = None,
        work_item_id: str | None = None,
    ) -> JsonObject:
        """This Context's exact history, newest first, as ``me.context.history``."""

        page = await self.context.history(
            limit=limit, before=before, work_item_id=work_item_id
        )
        return _JSON_OBJECT.validate_python(page)

    async def capabilities(self) -> JsonObject:
        """The Plugins and applications this Context can use now."""

        return _JSON_OBJECT.validate_python(await self.context.capabilities())

    def __repr__(self) -> str:
        parent = "None" if self.parent is None else repr(self.parent)
        return (
            f"<me context={self.context!r} parent={parent} "
            f"workspace={str(self.workspace)!r}>"
        )


__all__ = ["CodeRunMe"]
