"""Every passage teaching the work lifecycle -- its event wakes included -- leaves with it.

Each configuration's effective builtin tool surface is read for the work
passages the complete runtime declares: one that holds the work lifecycle
teaches every one of them, and one without it carries none in any text.
"""

from __future__ import annotations

from functools import cache

import pytest
from helpers.builtin_plugins import builtin_plugin_package_snapshot, builtin_registry
from perdura.abi.plugin.permission import module_is_withdrawn
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.app.ablation_surfaces import WORK_TOOL_MODULE
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.kernel.ablation import AblationLevel, AblationPolicy


@cache
def _registry(level: AblationLevel) -> PluginRegistry:
    return builtin_registry(AblationPolicy(level=level))


def _texts(snapshot: ToolDocsSnapshot) -> tuple[str, ...]:
    return (
        *(
            text
            for docs in snapshot.module_docs.values()
            for text in (docs.prompt_summary, docs.info_doc)
        ),
        *(
            text
            for spec in snapshot.tool_specs
            for text in (spec.description, spec.signature)
        ),
        *(
            text
            for shape in snapshot.shape_docs.values()
            for text in (
                shape.summary,
                *(shape_field.description for shape_field in shape.fields),
            )
        ),
        *(spec.description for spec in snapshot.handle_specs),
        *(
            text
            for spec in snapshot.handle_specs
            for method in spec.methods
            for text in (method.description, method.signature)
        ),
    )


def _work_passages() -> tuple[str, ...]:
    return tuple(
        passage.passage
        for package in builtin_plugin_package_snapshot()
        if package.declarations is not None
        for declaration in package.declarations.tools
        for passage in declaration.taught_passages
        if module_is_withdrawn(passage.module, withdrawn=frozenset({WORK_TOOL_MODULE}))
    )


def test_the_complete_runtime_teaches_every_work_passage_it_declares() -> None:
    texts = _texts(_registry(AblationLevel.FULL).build_tool_docs_snapshot())

    assert _work_passages()
    assert all(any(passage in text for text in texts) for passage in _work_passages())


@pytest.mark.parametrize("level", list(AblationLevel), ids=lambda level: level.value)
def test_a_configuration_teaches_work_passages_exactly_where_it_holds_the_work_lifecycle(
    level: AblationLevel,
) -> None:
    policy = AblationPolicy(level=level)
    texts = _texts(_registry(level).build_tool_docs_snapshot())

    taught = {
        passage
        for passage in _work_passages()
        if any(passage in text for text in texts)
    }

    assert taught == (set(_work_passages()) if policy.commitment_authority else set())
