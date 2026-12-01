from __future__ import annotations

import pytest
from helpers.builtin_plugins import builtin_registry
from perdura.abi.tool.bounds import DeclaredBound
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.plugins.tool.docs import render_info


def _declared_doc_bounds(
    registry: PluginRegistry,
) -> list[tuple[str, DeclaredBound]]:
    snapshot = registry.build_tool_docs_snapshot()
    rows: list[tuple[str, DeclaredBound]] = []
    for name in snapshot.module_nodes:
        docs = registry.get_module_docs(name)
        if docs is None:
            continue
        rows.extend((name, bound) for bound in docs.bounds)
    for spec in registry.visible_tool_specs():
        rows.extend((spec.qualified_name, bound) for bound in spec.bounds)
    return rows


_DECLARED_DOC_BOUNDS = _declared_doc_bounds(builtin_registry())


@pytest.mark.parametrize(
    ("owner", "bound"),
    [
        pytest.param(owner, bound, id=f"{owner}:{bound.name}")
        for owner, bound in _DECLARED_DOC_BOUNDS
    ],
)
def test_a_changed_bound_changes_the_man_page(
    monkeypatch: pytest.MonkeyPatch, owner: str, bound: DeclaredBound
) -> None:
    registry = builtin_registry()
    before = render_info(
        owner, tool_docs_snapshot=registry.build_tool_docs_snapshot()
    ).text
    current = getattr(bound.module, bound.attribute)
    monkeypatch.setattr(bound.module, bound.attribute, current + 7)
    after = render_info(
        owner, tool_docs_snapshot=registry.build_tool_docs_snapshot()
    ).text

    assert after != before


def test_the_snapshot_leaves_no_placeholder() -> None:
    snapshot = builtin_registry().build_tool_docs_snapshot()
    texts: list[str] = []
    for docs in snapshot.module_docs.values():
        texts.extend((docs.prompt_summary, docs.info_doc))
    for spec in snapshot.tool_specs:
        texts.extend((spec.description, spec.signature))
    for spec in snapshot.handle_specs:
        texts.append(spec.description)
        texts.extend(method.description for method in spec.methods)
        texts.extend(description for _, description in spec.state.field_descriptions)
    leftover = [text for text in texts if "${" in text]
    assert leftover == []
