"""The static catalog names calls by module and Handle type; man() signs them.

Rendered as the native prompt lists capabilities, from the real builtin registry
for each role: Personal (depth 1), a workspace (depth 2) and a worker (depth 3).
Assertions read structure -- entry kinds, names, nesting -- never prose.
"""

from __future__ import annotations

import re

import pytest
from helpers.builtin_plugins import builtin_registry
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.catalog import (
    capability_catalog,
    project_callable_capabilities,
    render_capability_catalog,
)
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.plugins.tool.docs import render_info
from perdura.primitive.identities import ContextId

_ROLE_DEPTHS = (1, 2, 3)
_CHANNEL_TYPES = ("ChannelHandle",)
# The order the Host lists modules in.
_MODULE_ORDER = ("workspace", "agents", "comms")


def _snapshot(depth: int) -> ToolDocsSnapshot:
    nodes: list[ContextRecord] = []
    for index in range(depth):
        nodes.append(
            ContextRecord(
                context_id=ContextId(f"agent-{index}"),
                parent_context_id=None if not nodes else nodes[-1].context_id,
                layer=(AgentRole.PERSONAL, AgentRole.WORKSPACE, AgentRole.CHILD)[
                    min(len(nodes), 2)
                ],
                instructions="Work",
            )
        )
    configuration = resolve_context(ContextLineage(nodes=tuple(nodes)))
    return builtin_registry().context_tool_docs(configuration)


def _catalog_lines(snapshot: ToolDocsSnapshot) -> list[str]:
    return list(
        render_capability_catalog(
            project_callable_capabilities(snapshot, module_order=_MODULE_ORDER)
        )
    )


def _introduced_types(lines: list[str]) -> list[str]:
    """Every Handle type the catalog introduces, ambient or under a module."""

    introduced: list[str] = []
    for line in lines:
        stripped = line.strip()
        ambient = re.match(r"handle (\w+)", stripped)
        if ambient:
            introduced.append(ambient.group(1))
            continue
        under_module = re.match(r"(\w+Handle|BrowserSession)(:|$)", stripped)
        if under_module:
            introduced.append(under_module.group(1))
    return introduced


@pytest.mark.parametrize("depth", _ROLE_DEPTHS)
def test_each_handle_type_is_introduced_once(depth: int) -> None:
    snapshot = _snapshot(depth)
    introduced = _introduced_types(_catalog_lines(snapshot))

    assert len(introduced) == len(set(introduced))
    for handle_type in (*_CHANNEL_TYPES, "PackagesHandle", "PackageHandle"):
        assert introduced.count(handle_type) == 1


@pytest.mark.parametrize("names_only", (False, True))
@pytest.mark.parametrize("depth", _ROLE_DEPTHS)
def test_an_entry_holds_everything_that_stands_inside_it(
    depth: int, names_only: bool
) -> None:
    capabilities = project_callable_capabilities(
        _snapshot(depth), module_order=_MODULE_ORDER
    )
    entries = capability_catalog(capabilities, names_only=names_only)

    for entry in entries:
        assert not entry.lines[0].startswith(" ")
        assert all(line.startswith(" ") for line in entry.lines[1:]), entry.name
    assert len({entry.name for entry in entries}) == len(entries)


@pytest.mark.parametrize("depth", _ROLE_DEPTHS)
def test_handle_summaries_never_exclude_their_own_methods(depth: int) -> None:
    """Read folded method relations as an Agent would read the real prompt."""
    lines = _catalog_lines(_snapshot(depth))
    relations = [line for line in lines if "'s methods" in line]
    assert relations
    for line in relations:
        _, _, methods = line.partition("'s methods")
        excluded, _, added = methods.partition(", and ")
        missing = re.findall(r"\b\w+\b", excluded.removeprefix(" except "))
        own = re.findall(r"\b\w+\b", added)
        assert set(missing).isdisjoint(own), line
        assert len(missing + own) == len(set(missing + own)), line


@pytest.mark.parametrize("depth", _ROLE_DEPTHS)
def test_man_of_a_listed_name_returns_its_signature(depth: int) -> None:
    snapshot = _snapshot(depth)
    listed = {
        "PackagesHandle.install": "def install(",
        "ChannelHandle.reply": "async def reply(",
        "workspace.plugins.dev.pack": "await workspace.plugins.dev.pack(",
        "workspace.plugins.list": "await workspace.plugins.list(",
    }
    for target, call in listed.items():
        assert render_info(target, tool_docs_snapshot=snapshot).text.startswith(call)


def test_the_rendering_defects_are_fixed() -> None:
    snapshot = _snapshot(2)
    approval = render_info(
        "ChannelHandle.request_approval", tool_docs_snapshot=snapshot
    )
    confirmation = render_info(
        "ChannelHandle.request_confirmation", tool_docs_snapshot=snapshot
    )
    activation = render_info("IMActivationHandle", tool_docs_snapshot=snapshot)

    approval_signature = approval.text.splitlines()[0]
    assert "requirements" in approval_signature and "level" in approval_signature
    assert "requested_source" not in approval_signature
    confirmation_signature = confirmation.text.splitlines()[0]
    assert confirmation_signature.startswith("def request_confirmation(")
    assert "question: str" in confirmation_signature
    assert "body: str" in confirmation_signature
    assert "attached_by_first_message" in activation.text

    catalog = [line.strip() for line in _catalog_lines(snapshot)]
    for method in (
        "request_confirmation",
        "request_input",
        "request_secret",
        "request_choice",
        "request_choices",
    ):
        page = render_info(f"ChannelHandle.{method}", tool_docs_snapshot=snapshot)
        assert catalog.count(page.text.splitlines()[0]) == 1


@pytest.mark.parametrize("depth", _ROLE_DEPTHS)
def test_the_unqualified_index_is_the_same_folded_catalog(depth: int) -> None:
    snapshot = _snapshot(depth)
    index = render_info(tool_docs_snapshot=snapshot).text.splitlines()
    introduced = _introduced_types(index)

    assert len(introduced) == len(set(introduced))
    assert set(introduced) == set(_introduced_types(_catalog_lines(snapshot)))


@pytest.mark.parametrize("depth", (2, 3))
def test_the_browser_row_sends_the_agent_to_man_before_first_use(depth: int) -> None:
    lines = _catalog_lines(_snapshot(depth))
    browser = next(line for line in lines if line.startswith("module browser:"))

    assert "man('PageHandle')" in browser


def _signed_methods(page_text: str) -> dict[str, str]:
    """Each method the page prints a signature for, by name, with its return."""

    return {
        match.group(1): match.group(2)
        for match in re.finditer(
            r"^\s*(?:async )?def (\w+)\(.*\) -> (.+)$", page_text, flags=re.MULTILINE
        )
    }


def test_man_of_a_page_names_the_members_that_differ_from_playwright() -> None:
    """The PageHandle page says up front which results and waits differ.

    Every member it names is printed with its signature on the same page, so
    one read gives the call form without a second lookup.
    """

    page = render_info("PageHandle", tool_docs_snapshot=_snapshot(3))
    summary = page.text.splitlines()[1]
    signed = _signed_methods(page.text)
    navigations = ("goto", "reload", "go_back", "go_forward")
    reads = ("requests", "console_messages", "page_errors")
    waits = ("wait_for_url", "wait_for_load_state", "wait_for_event")

    for name in (*navigations, *reads, "screenshot"):
        assert re.search(rf"\b{name}\b", summary), name
    for name in navigations:
        assert signed[name].startswith("dict["), name
    for name in reads:
        assert signed[name].startswith("list[dict["), name
    assert signed["screenshot"] == "str"
    for name in waits:
        assert signed[name] == "BrowserWaitHandle", name
    assert "wait_for_" in summary and "BrowserWaitHandle" in summary
    assert "timeout" in summary and "AttributeError" in summary


def test_man_of_a_locator_signs_its_differing_members() -> None:
    page = render_info("LocatorHandle", tool_docs_snapshot=_snapshot(3))
    summary = page.text.splitlines()[1]
    signed = _signed_methods(page.text)

    assert "screenshot" in summary and "BrowserWaitHandle" in summary
    assert signed["screenshot"] == "str"
    assert signed["wait_for"] == "BrowserWaitHandle"
    assert signed["all"] == "list[LocatorHandle]"
    assert {"evaluate", "evaluate_all", "aria_snapshot"} <= set(signed)
