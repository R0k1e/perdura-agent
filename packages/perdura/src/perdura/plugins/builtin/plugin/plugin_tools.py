from __future__ import annotations

from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.browser import BROWSER_TOOL_MODULE
from perdura.abi.plugin.catalog import (
    PluginAdmissionStatus,
    PluginComponent,
    PluginInstallFacts,
    PluginLibraryView,
)
from perdura.abi.plugin.external import (
    PluginExternalCandidateId,
    PluginExternalCandidatesView,
)
from perdura.abi.tool.availability import OWN_SPACE, PERSONAL_ONLY
from perdura.abi.tool.definition import Tool, tool_contract
from perdura.abi.tool.registration import builtin_tool
from perdura.abi.tool.specification import (
    CallableExecutionKind,
    CallableExecutionSpec,
    ToolCallKind,
    ToolGist,
    ToolReturnKind,
    ToolTier,
)
from pydantic import BaseModel, ConfigDict


class PluginDraftResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    version: str
    path: str


class PluginPackageBuildResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    version: str
    path: str
    content_digest: str
    components: tuple[PluginComponent, ...] = ()


class PluginInstallPreparation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    version: str
    content_digest: str
    facts: PluginInstallFacts


class PluginRemoteInstallPreparation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    candidate_id: PluginExternalCandidateId
    name: str
    version: str
    content_digest: str
    source: str


class PluginInstallResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    version: str
    content_digest: str
    artifact_location: str
    status: PluginAdmissionStatus


class PluginInstallReceipt(PluginInstallResult):
    """The install result the Agent receives, with the link to an app it enabled."""

    app_link: str | None


class PluginRemovedResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    version: str
    status: str


class PluginConfigurationResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    scope: str
    status: str


PLUGIN_TOOL_MODULE = "workspace.plugins"
"""Where the Agent administers Plugins, and what their permissions are scoped to."""

PLUGIN_DEV_TOOL_MODULE = "workspace.plugins.dev"
# Catalog removal changes the instance, so it is Personal's.
INSTANCE_PLUGIN_TOOL_MODULE = "instance.plugins"
"""Where the Agent authors a Plugin package."""


async def _call(ctx: ISandboxCtx, operation: str, arguments: JsonObject) -> JsonObject:
    result = await ctx.sys_call(operation, arguments)
    if not isinstance(result, dict):
        raise ValueError(
            "plugin tool expected a JSON object result; "
            f"operation={operation!r} result_type={type(result).__qualname__!r}"
        )
    return result


def _execution(operation: str) -> CallableExecutionSpec:
    return CallableExecutionSpec(
        kind=CallableExecutionKind.KERNEL_CALL,
        kernel_ops=frozenset({operation}),
    )


def _install_execution() -> CallableExecutionSpec:
    return CallableExecutionSpec(
        kind=CallableExecutionKind.KERNEL_CALL,
        kernel_ops=frozenset(
            {
                "plugin_prepare_install",
                "plugin_install",
                ContextHostOperation.ENABLE_PLUGIN.value,
            }
        ),
    )


def _remote_install_execution() -> CallableExecutionSpec:
    return CallableExecutionSpec(
        kind=CallableExecutionKind.KERNEL_CALL,
        kernel_ops=frozenset(
            {"plugin_prepare_remote_install", "plugin_install_remote"}
        ),
    )


@builtin_tool(module=PLUGIN_TOOL_MODULE)
class PluginListTool(Tool):
    contract = tool_contract(
        name="list",
        execution=_execution("plugin_list"),
        description=(
            "List the shared Plugin catalog package families and exact immutable versions."
        ),
        signature="await workspace.plugins.list() -> PluginCatalogDict",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(self) -> dict[str, object]:
        library = PluginLibraryView.model_validate(
            await _call(self._ctx, "plugin_list", {})
        )
        return {
            "packages": [
                {
                    "name": family.name,
                    "latest_version": family.latest_version,
                    "unavailable_reason": (
                        "Chromium is missing; ask the person to install the browser."
                        if str(family.name) == "tool-browser"
                        and self._ctx.tool_docs_snapshot is not None
                        and BROWSER_TOOL_MODULE
                        in self._ctx.tool_docs_snapshot.withdrawn_modules
                        else None
                    ),
                    "versions": [
                        {
                            key: value
                            for key, value in version.model_dump(mode="json").items()
                            if key not in {"content_digest", "artifact_location"}
                        }
                        for version in family.versions
                    ],
                }
                for family in library.packages
            ]
        }


REMOTE_INSTALL_GUIDANCE = "the result is discovery metadata only; use workspace.plugins.install_remote with the returned candidate identity to admit one candidate into the shared Plugin catalog."


@builtin_tool(module=PLUGIN_TOOL_MODULE)
class PluginSearchTool(Tool):
    contract = tool_contract(
        name="search",
        execution=_execution("plugin_search"),
        description=(
            "Search trusted external Plugin sources visible to this Host: "
            + REMOTE_INSTALL_GUIDANCE
        ),
        signature=(
            "await workspace.plugins.search(query: str | None = None, source: str | None = None) "
            "-> PluginExternalCandidatesDict"
        ),
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.EXTERNAL,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(
        self,
        query: str | None = None,
        source: str | None = None,
    ) -> dict[str, object]:
        arguments: JsonObject = {}
        if query is not None:
            arguments["query"] = query
        if source is not None:
            arguments["source"] = source
        return PluginExternalCandidatesView.model_validate(
            await _call(self._ctx, "plugin_search", arguments)
        ).model_dump(mode="json")


@builtin_tool(module=PLUGIN_DEV_TOOL_MODULE)
class PluginNewTool(Tool):
    contract = tool_contract(
        name="new",
        execution=_execution("plugin_new"),
        description='Create an editable App draft under me.agentdir in a workspace. Use a trusted template (list, glance, manage or tool) when it fits. Otherwise use template="own-page" for a page that calls its status command and renders the result.',
        signature="await workspace.plugins.dev.new(name: str, version: str, *, template: str | None = None) -> PluginDraftResultDict",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(
        self, name: str, version: str, *, template: str | None = None
    ) -> dict[str, object]:
        arguments: JsonObject = {"name": name, "version": version}
        if template is not None:
            arguments["template"] = template
        return PluginDraftResult.model_validate(
            await _call(self._ctx, "plugin_new", arguments)
        ).model_dump(mode="json")


@builtin_tool(module=PLUGIN_DEV_TOOL_MODULE)
class PluginCheckoutTool(Tool):
    contract = tool_contract(
        name="checkout",
        execution=_execution("plugin_checkout"),
        description=(
            "Materialize one exact Catalog package under me.agentdir. Check out an App in a workspace."
        ),
        signature="await workspace.plugins.dev.checkout(name: str, version: str) -> PluginDraftResultDict",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(self, name: str, version: str) -> dict[str, object]:
        return PluginDraftResult.model_validate(
            await _call(
                self._ctx, "plugin_checkout", {"name": name, "version": version}
            )
        ).model_dump(mode="json")


@builtin_tool(module=PLUGIN_DEV_TOOL_MODULE)
class PluginPackTool(Tool):
    contract = tool_contract(
        name="pack",
        execution=_execution("plugin_pack"),
        description=(
            "Validate one source directory and pack it into a deterministic portable ZIP. Pack an App in a workspace."
        ),
        signature="await workspace.plugins.dev.pack(path: str) -> PluginPackageBuildResultDict",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(self, path: str) -> dict[str, object]:
        return PluginPackageBuildResult.model_validate(
            await _call(self._ctx, "plugin_pack", {"path": path})
        ).model_dump(mode="json")


@builtin_tool(module=PLUGIN_TOOL_MODULE)
class PluginInstallTool(Tool):
    contract = tool_contract(
        name="install",
        availability=OWN_SPACE,
        execution=_install_execution(),
        description=(
            "Install a source directory (including a bare Skill directory) or canonical ZIP at an absolute path under me.workspace, me.userdir or me.agentdir. Install an authored App in a workspace. The package enters the shared Plugin catalog and is enabled here in one call. The person approves this package here once, seeing its name, version, purpose, UI and requirements; Always also covers later versions here. Child Agents ask the Agent managing their workspace to install."
        ),
        signature="await workspace.plugins.install(path: str) -> PluginInstallResultDict",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(self, path: str) -> dict[str, object]:
        preparation = PluginInstallPreparation.model_validate(
            await _call(self._ctx, "plugin_prepare_install", {"path": path})
        )
        installed = PluginInstallResult.model_validate(
            await _call(
                self._ctx,
                "plugin_install",
                {
                    "path": path,
                    "name": preparation.name,
                    "version": preparation.version,
                    "content_digest": preparation.content_digest,
                    "context_id": self._ctx.context_id,
                    "facts": preparation.facts.model_dump(mode="json"),
                },
            )
        )
        enabled = await _call(
            self._ctx,
            ContextHostOperation.ENABLE_PLUGIN.value,
            {
                "name": installed.name,
                "version": installed.version,
                "context_id": self._ctx.context_id,
            },
        )
        app_link = enabled.get("app_link")
        return PluginInstallReceipt(
            **installed.model_dump(),
            app_link=app_link if isinstance(app_link, str) else None,
        ).model_dump(mode="json")


@builtin_tool(module=PLUGIN_TOOL_MODULE)
class PluginInstallRemoteTool(Tool):
    contract = tool_contract(
        name="install_remote",
        availability=OWN_SPACE,
        execution=_remote_install_execution(),
        description=(
            "Admit one exact candidate returned by workspace.plugins.search() into the "
            "shared Plugin catalog every Job shares: installation does not enable it "
            "and installs no vendor CLI Plugin. This uses a trusted source "
            "adapter and revalidates the candidate identity before admission."
        ),
        signature="await workspace.plugins.install_remote(candidate_id: str) -> PluginInstallResultDict",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(self, candidate_id: str) -> dict[str, object]:
        preparation = PluginRemoteInstallPreparation.model_validate(
            await _call(
                self._ctx,
                "plugin_prepare_remote_install",
                {"candidate_id": candidate_id},
            )
        )
        installed = PluginInstallResult.model_validate(
            await _call(
                self._ctx,
                "plugin_install_remote",
                {
                    "candidate_id": preparation.candidate_id,
                    "name": preparation.name,
                    "version": preparation.version,
                    "content_digest": preparation.content_digest,
                },
            )
        )
        return PluginInstallReceipt(**installed.model_dump(), app_link=None).model_dump(
            mode="json"
        )


@builtin_tool(module=INSTANCE_PLUGIN_TOOL_MODULE)
class PluginRemoveTool(Tool):
    contract = tool_contract(
        name="remove",
        availability=PERSONAL_ONLY,
        execution=_execution("plugin_remove"),
        description=(
            "Remove one exact unreferenced non-built-in package from the shared "
            "Plugin catalog. The person approves this exact change on a card; a "
            "denied card changes nothing."
        ),
        signature="await instance.plugins.remove(name: str, version: str) -> PluginRemovedResultDict",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(self, name: str, version: str) -> dict[str, object]:
        return PluginRemovedResult.model_validate(
            await _call(self._ctx, "plugin_remove", {"name": name, "version": version})
        ).model_dump(mode="json")
