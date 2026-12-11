"""Prose documentation for the workspace.plugins Agent module."""

from __future__ import annotations

from perdura.abi.plugin.browser import BROWSER_TOOL_MODULE
from perdura.abi.plugin.catalog import (
    PluginActivationResult,
    PluginCatalogFamilyView,
    PluginCatalogVersionView,
    PluginDeactivationResult,
    PluginLibraryView,
)
from perdura.abi.plugin.external import (
    PluginExternalCandidatesView,
    PluginExternalCandidateView,
    PluginExternalSourceStatusView,
)
from perdura.abi.plugin.host_ports import scope_write_rows
from perdura.abi.tool.availability import OWN_SPACE
from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.abi.tool.shape_documentation import (
    ShapeDoc,
    ShapeFieldDoc,
    shape_doc_from_model,
)
from perdura.abi.tool.taught_passage import SkillTaughtPassages, TaughtPassage
from perdura.plugins.builtin.plugin.execution_provider import PluginExecutionProvider
from perdura.plugins.builtin.plugin.plugin_tools import (
    PLUGIN_TOOL_MODULE,
    REMOTE_INSTALL_GUIDANCE,
    PluginConfigurationResult,
    PluginDraftResult,
    PluginInstallReceipt,
    PluginPackageBuildResult,
    PluginRemoteInstallPreparation,
    PluginRemovedResult,
)

# The passages of the plugin-authoring Skill (skills/plugin-authoring/SKILL.md)
# that hold the workflow on a WorkItem. Quoted exactly; a Skill body that no
# longer contains one is refused when it is pinned.
_AUTHORING_SKILL_WORK_PASSAGES = (
    "Select the currently visible authoring `WorkItemHandle` and keep it in\n"
    "`authoring_work`; do not infer a WorkItem from the Channel or silently choose\n"
    "among several open WorkItems. Every request below registers that exact\n"
    "request as `authoring_work`'s wait before suspension. ",
    "await authoring_work.wait(intake_request)\n",
    "await authoring_work.wait(refinement_request)\n",
    "    await authoring_work.cancel()\n",
    "await authoring_work.complete()\n",
)


# The UI-verification step of the same Skill, which teaches the browser. Quoted
# exactly; a Skill body that no longer contains it is refused when it is pinned.
_AUTHORING_SKILL_BROWSER_PASSAGE = (
    "Check that the UI descriptor lists the expected Bridge ports. The reserved\n"
    "location opens the exact enabled app in the Agent's browser, with the Dashboard\n"
    "theme and the owning Context's authority for the declared ports.\n"
    "\n"
    "```python\n"
    "from urllib.parse import quote\n"
    "\n"
    "session = await browser.create()\n"
    "page = await session.new_page()\n"
    'version = quote(plugin["version"], safe="")\n'
    "await page.goto(f\"http://plugin-ui.perdura.invalid/{plugin['name']}/{version}\")\n"
    'plugin_ui = page.frame_locator("iframe.dashboard-frame")\n'
    "```\n"
    "\n"
    "Once the app's main controls are visible, capture and inspect both layouts:\n"
    "\n"
    "```python\n"
    "screenshots = {}\n"
    "for width in (1440, 390):\n"
    '    await page.set_viewport_size({"width": width, "height": 900})\n'
    "    screenshots[width] = await page.screenshot()\n"
    "    await show(path=screenshots[width])\n"
    "```\n"
    "\n"
    "Exercise the main actions with reviewed inputs and check their visible results.\n"
    "For an action whose result arrives asynchronously, wait on the result control:\n"
    "\n"
    "```python\n"
    'await plugin_ui.get_by_label("<request-specific input label>").fill("<reviewed test input>")\n'
    'await plugin_ui.get_by_role("button", name="<request-specific action label>").click()\n'
    'shown = await plugin_ui.get_by_test_id("<request-specific result id>").wait_for()\n'
    "await authoring_work.wait(shown, timeout=30)\n"
    "await suspend()\n"
    "```\n"
    "\n"
    "When the wait wakes the execution, compare the visible result with the agreed\n"
    "acceptance criteria. Read console errors and uncaught page errors after exercising the\n"
    "actions, then close the browser session when the checks are done.\n"
    "\n"
    "```python\n"
    'observed_text = await plugin_ui.get_by_test_id("<request-specific result id>").text_content()\n'
    'console_errors = [entry for entry in await page.console_messages() if entry["type"] == "error"]\n'
    "page_errors = await page.page_errors()\n"
    "await session.close()\n"
    "```\n"
    "\n"
    "Keep observed text and diagnostic details in Agent records or the WorkItem\n"
    "failure note. If a problem needs the person's help, use one sentence to explain\n"
    "what did not work and what they can do. For issues you can fix, update the\n"
    "source, give the changed build a new version, and reinstall through the same\n"
    "approval flow. Repeat the checks in a later execution with the updated binding\n"
    "until both layouts look right, the main actions produce the expected results,\n"
    "and the app's console and page errors are resolved.\n"
    "\n"
    "After verification succeeds, tell the person what works and give them\n"
    "`app_link`, unchanged, as the link that opens the app. Attach one verified\n"
    "screenshot using `files=[screenshots[1440]]` on the matching reply or Dashboard\n"
    "send operation.\n"
)

# The line of that passage that parks on a WorkItem.
_AUTHORING_SKILL_BROWSER_WORK_PASSAGES = (
    "await authoring_work.wait(shown, timeout=30)\n",
)

# The sentence of the module docs that sends an Agent to a Plugin UI's URL.
_PLUGIN_UI_URL_SENTENCE = (
    " The reserved Plugin UI location opens the exact enabled app in the Agent's"
    " browser under the owning Context's authority."
)


def get_module_taught_passages() -> tuple[TaughtPassage, ...]:
    """The passages of the plugin docs that teach the browser."""

    return (
        TaughtPassage(module=BROWSER_TOOL_MODULE, passage=_PLUGIN_UI_URL_SENTENCE),
        TaughtPassage(
            module="workspace.plugins",
            passage=REMOTE_INSTALL_GUIDANCE,
            availability=OWN_SPACE,
            replacement="the result is discovery metadata only; ask the Agent managing your workspace to install the selected candidate.",
        ),
    )


_AUTHORING_INSTALL_PASSAGE = "Install the exact authored source path directly when a ZIP is not required.\nPacking is not part of this path:\n\n```python\ninstalled = await workspace.plugins.install(path=plugin_path)\n```\n\nWhen a portable ZIP is required, pack the exact path returned by `workspace.plugins.dev.new()`\nor `workspace.plugins.dev.checkout()`, then install the returned ZIP:\n\n```python\npacked = await workspace.plugins.dev.pack(path=plugin_path)\ninstalled = await workspace.plugins.install(path=packed[\"path\"])\n```\n\nThe install enables the exact immutable identity it returns in this workspace.\nVerify the exact effective identity through `await me.context.capabilities()`;\ndo not infer a status field on the install receipt. Enabling an installed\npackage in another workspace is that workspace's own decision. A declaration change does not rewrite an already admitted execution's\nfrozen authority.\n\n"


def get_skill_taught_passages() -> tuple[SkillTaughtPassages, ...]:
    """The passages of this Plugin's Skills that teach another module."""

    return (
        SkillTaughtPassages(
            skill="plugin-authoring",
            # The browser passage comes first so a Host that withdrew both removes
            # it whole, before the work lines inside it are taken out of it.
            passages=(
                TaughtPassage(
                    module="workspace.plugins",
                    passage=_AUTHORING_INSTALL_PASSAGE,
                    availability=OWN_SPACE,
                    replacement="Ask the Agent managing your workspace to install the exact authored source path or packed ZIP, then verify its effective capabilities.\n\n",
                ),
                TaughtPassage(
                    module=BROWSER_TOOL_MODULE,
                    passage=_AUTHORING_SKILL_BROWSER_PASSAGE,
                ),
                *(
                    TaughtPassage(module="work", passage=passage)
                    for passage in (
                        *_AUTHORING_SKILL_WORK_PASSAGES,
                        *_AUTHORING_SKILL_BROWSER_WORK_PASSAGES,
                    )
                ),
            ),
        ),
    )


def get_module_docs() -> ModuleDocs:
    prompt_summary = "Manage capability packages available in your space."
    info_doc = (
        "await me.context.capabilities() shows effective Plugin bindings, their configuration and each Plugin UI. "
        + _PLUGIN_UI_URL_SENTENCE
        + ' Installation and binding changes apply when you continue after suspend; end this execution with await suspend(timeout=1). For App page kinds, read await man("workspace.plugins.dev"). For a Skill directory, installation also enables the package: after continuing, call skill.list(), activate its exact name, then read [Instructions] the following Step. A child asks the Agent managing its workspace to install it.'
    )
    return ModuleDocs(
        prompt_summary=prompt_summary,
        info_doc=info_doc,
        scope_writes=scope_write_rows(
            PluginExecutionProvider.operation_declarations(), module=PLUGIN_TOOL_MODULE
        ),
    )


def get_dev_module_docs() -> ModuleDocs:
    prompt_summary = "Create and edit capability packages."
    info_doc = (
        "Build an App in a workspace. From Personal, open a workspace for the App. "
        "In the workspace, create a draft with dev.new or dev.checkout, edit it, and optionally pack it with dev.pack before installing. "
        "Drafting, checking out and packing need no approval and write below me.agentdir.\n\n"
        "Pick the page kind by what the person asked for.\n"
        "\n"
        "- `list`: a feed, digest, leaderboard, watch list or search results. Each item has a title, an "
        "optional link and a few facts; buttons such as Refresh run a command.\n"
        "- `glance`: one screen to read at a glance, such as today's brief with to-dos and a schedule.\n"
        "- `manage`: records the person edits and tracks, such as a board, calendar or table with a chart.\n"
        "- `tool`: inputs that produce a result, such as a converter or calculator, with remembered inputs.\n"
        "- `form`: raw JSON access to a command, for debugging. Select it in `ui.command_app.widget`.\n"
        "\n"
        "Use `own-page` only for a layout none of these offers. It starts with the Dashboard's colours, type "
        "and controls in both themes; style with those and do not hard-code colours. It has no network or "
        "Dashboard access; a link opens when the person clicks it."
    )
    return ModuleDocs(prompt_summary=prompt_summary, info_doc=info_doc)


def get_module_shape_docs() -> tuple[ShapeDoc, ...]:
    draft = shape_doc_from_model(
        PluginDraftResult,
        name="PluginDraftResultDict",
        summary="Editable Plugin draft returned by workspace.plugins.dev.new() or workspace.plugins.dev.checkout().",
        descriptions={
            "name": "Plugin package name.",
            "version": "Exact package version.",
            "path": "Absolute capability path to the source directory.",
        },
        type_text={"name": "str", "version": "str", "path": "str"},
    )
    package_build = shape_doc_from_model(
        PluginPackageBuildResult,
        name="PluginPackageBuildResultDict",
        summary="Deterministic package artifact metadata returned by workspace.plugins.dev.pack().",
        descriptions={
            "name": "Plugin package name.",
            "version": "Exact package version.",
            "path": "Absolute capability path to the generated ZIP.",
            "content_digest": "Canonical package digest.",
            "components": "Portable package components discovered during packing.",
        },
        type_text={
            "name": "str",
            "version": "str",
            "path": "str",
            "content_digest": "str",
            "components": "list[str]",
        },
    )
    install = shape_doc_from_model(
        PluginInstallReceipt,
        name="PluginInstallResultDict",
        summary="Catalog admission receipt returned by workspace.plugins.install().",
        descriptions={
            "name": "Admitted package name.",
            "version": "Admitted package version.",
            "content_digest": "Canonical package digest.",
            "artifact_location": "Catalog artifact location.",
            "status": "Admission status.",
            "app_link": "Dashboard link that opens the enabled app's page for the person; None without an app here.",
        },
        type_text={
            "name": "str",
            "version": "str",
            "content_digest": "str",
            "artifact_location": "str",
            "status": "str",
            "app_link": "str | None",
        },
    )
    remote_preparation = shape_doc_from_model(
        PluginRemoteInstallPreparation,
        name="PluginRemoteInstallPreparationDict",
        summary="Candidate identity returned internally by workspace.plugins.install_remote().",
        descriptions={
            "candidate_id": "Opaque candidate identity returned by workspace.plugins.search().",
            "name": "Candidate package name.",
            "version": "Exact candidate package version.",
            "content_digest": "Candidate package digest.",
            "source": "Trusted discovery source.",
        },
        type_text={
            "candidate_id": "str",
            "name": "str",
            "version": "str",
            "content_digest": "str",
            "source": "str",
        },
    )
    activation = shape_doc_from_model(
        PluginActivationResult,
        name="PluginActivationResultDict",
        summary="Exact package/scope/status receipt returned by workspace.plugins.enable().",
        descriptions={
            "name": "Affected package name.",
            "version": "Affected package version.",
            "scope": "Instance, Job, or Task owner scope.",
            "status": "Committed lifecycle status.",
            "activation_message_id": "Activation Message identity.",
        },
        type_text={
            "name": "str",
            "version": "str",
            "scope": "str",
            "status": "str",
            "activation_message_id": "str",
        },
    )
    deactivation = shape_doc_from_model(
        PluginDeactivationResult,
        name="PluginDeactivationResultDict",
        summary="Exact package/scope/status receipt returned by workspace.plugins.disable().",
        descriptions={
            "name": "Affected package family.",
            "scope": "Instance, Job, or Task owner scope.",
            "status": "Committed lifecycle status.",
        },
        type_text={"name": "str", "scope": "str", "status": "str"},
    )
    configuration = shape_doc_from_model(
        PluginConfigurationResult,
        name="PluginConfigurationResultDict",
        summary="Exact package/scope/status receipt returned by workspace.plugins.configure().",
        descriptions={
            "name": "Configured package family.",
            "scope": "Instance, Job, or Task owner scope.",
            "status": "Committed configuration status.",
        },
        type_text={"name": "str", "scope": "str", "status": "str"},
    )
    removed = shape_doc_from_model(
        PluginRemovedResult,
        name="PluginRemovedResultDict",
        summary="Exact package/version/status receipt returned by instance.plugins.remove().",
        descriptions={
            "name": "Removed package family.",
            "version": "Removed package version.",
            "status": "Committed removal status.",
        },
        type_text={"name": "str", "version": "str", "status": "str"},
    )
    catalog_version = shape_doc_from_model(
        PluginCatalogVersionView,
        name="PluginCatalogVersionDict",
        summary="One immutable Catalog package version, inside PluginCatalogDict.packages.",
        descriptions={
            "version": "Exact package version.",
            "description": "Package description.",
            "artifact_location": "Where the Backend stores this version's artifact.",
            "content_digest": "Canonical package digest.",
            "components": "Portable package components discovered when it was packed.",
            "surfaces": "Declared contribution surfaces this version provides.",
            "removable": "Whether instance.plugins.remove() can remove this version now.",
            "core": "True for a core plugin, which workspace.plugins.disable() refuses and which stays enabled.",
            "refusal": "Why this Host rejects the stored package, or None; a refused version is never loaded or enabled and can only be removed.",
        },
        type_text={
            "version": "str",
            "description": "str",
            "artifact_location": "str",
            "content_digest": "str",
            "components": "list[str]",
            "surfaces": "list[str]",
            "removable": "bool",
            "core": "bool",
            "refusal": "str | None",
        },
    )
    catalog_version = catalog_version.model_copy(
        update={
            "fields": tuple(
                field
                for field in catalog_version.fields
                if field.name not in {"content_digest", "artifact_location"}
            )
        }
    )
    catalog_family = shape_doc_from_model(
        PluginCatalogFamilyView,
        name="PluginCatalogFamilyDict",
        summary="One Catalog package family and its immutable versions, inside PluginCatalogDict.packages.",
        descriptions={
            "name": "Package family name.",
            "latest_version": "Newest admitted version.",
            "versions": "Every admitted version of this package family.",
        },
        type_text={
            "name": "str",
            "latest_version": "str",
            "versions": "list[PluginCatalogVersionDict]",
        },
    )
    catalog_family = catalog_family.model_copy(
        update={
            "fields": (
                *catalog_family.fields,
                ShapeFieldDoc(
                    name="unavailable_reason",
                    type_text="str | None",
                    description="Why this package cannot currently be enabled; None when no local prerequisite is missing.",
                ),
            )
        }
    )
    catalog = shape_doc_from_model(
        PluginLibraryView,
        name="PluginCatalogDict",
        summary="Shared package families and immutable versions returned by workspace.plugins.list().",
        descriptions={
            "packages": "Catalog package families and their immutable versions."
        },
        type_text={"packages": "list[PluginCatalogFamilyDict]"},
    )
    external_source_status = shape_doc_from_model(
        PluginExternalSourceStatusView,
        name="PluginExternalSourceStatusDict",
        summary="One trusted discovery source's status, inside PluginExternalCandidatesDict.sources.",
        descriptions={
            "source": "Trusted discovery source name.",
            "available": "Whether this source answered.",
            "installed_count": "How many candidates from this source are already installed.",
            "message": "Diagnostic detail when the source did not answer normally.",
            "pending": "Whether this source was still being read; always false for workspace.plugins.search().",
        },
        type_text={
            "source": "str",
            "available": "bool",
            "installed_count": "int",
            "message": "str",
            "pending": "bool",
        },
    )
    external_candidate = shape_doc_from_model(
        PluginExternalCandidateView,
        name="PluginExternalCandidateDict",
        summary="One discovered external candidate, inside PluginExternalCandidatesDict.candidates.",
        descriptions={
            "candidate_id": "Opaque candidate identity to pass to workspace.plugins.install_remote().",
            "source": "Trusted discovery source this candidate came from.",
            "kind": "How this candidate was found, independent of status.",
            "name": "Candidate package name.",
            "version": "Candidate package version, or None until install_remote reads the package.",
            "description": "Candidate package description.",
            "enabled": "Whether the source adapter reports this candidate as enabled.",
            "status": "Candidate admission status; ready and checked_at_import candidates can be installed, the latter after its package is read and checked.",
            "reason": "Why the candidate cannot be installed, when its status is unsupported or disabled; None otherwise.",
            "display_name": "Source-declared display name, or None.",
            "author": "Author name the source declares, or None.",
            "homepage": "Homepage link the source declares, or None.",
            "repository": "GitHub repository the package is read from, or None.",
            "source_path": "Package directory inside that repository, or None for its root.",
            "category": "Source-declared category, or None.",
        },
        type_text={
            "candidate_id": "str",
            "source": "str",
            "kind": "str",
            "name": "str",
            "version": "str | None",
            "description": "str",
            "enabled": "bool",
            "status": "str",
            "reason": "str | None",
            "display_name": "str | None",
            "author": "str | None",
            "homepage": "str | None",
            "repository": "str | None",
            "source_path": "str | None",
            "category": "str | None",
        },
    )
    external_candidates = shape_doc_from_model(
        PluginExternalCandidatesView,
        name="PluginExternalCandidatesDict",
        summary="Trusted-source discovery result returned by workspace.plugins.search().",
        descriptions={
            "sources": "Every trusted discovery source queried and its status.",
            "candidates": "Discovered candidates from those sources.",
        },
        type_text={
            "sources": "list[PluginExternalSourceStatusDict]",
            "candidates": "list[PluginExternalCandidateDict]",
        },
    )
    return (
        catalog_version,
        catalog_family,
        catalog,
        external_source_status,
        external_candidate,
        external_candidates,
        draft,
        package_build,
        install,
        remote_preparation,
        activation,
        deactivation,
        configuration,
        removed,
    )


__all__ = ["get_module_docs", "get_module_shape_docs"]
